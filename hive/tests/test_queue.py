"""网关队列（SchedulerService）的离线单元测试。

这些用例不碰 HTTP：直接 submit + wait，用真实的
`AdaptiveBatcher` / `AdmissionController`，能精确控制“什么时候 release”。
"""

import time

from hive.gateway.queue import QueueConfig, SchedulerService
from hive.kernel.admission import AdmissionConfig, AdmissionController
from hive.kernel.scheduler import AdaptiveBatcher, BatchConfig


def _service(
    max_inflight: int = 1,
    max_queue_depth: int = 8,
    estimated_service_s: float = 0.5,
    replica_free_kv_provider=None,
) -> tuple[SchedulerService, AdmissionController]:
    """造一个已启动的调度器 + 准入控制器。"""
    admission = AdmissionController(
        AdmissionConfig(
            max_inflight=max_inflight,
            min_free_kv_blocks=0,
            rate_per_s=1000,
            burst=1000,
        )
    )
    batcher = AdaptiveBatcher(
        BatchConfig(
            min_wait_ms=0,
            max_wait_ms=5,
            max_batch_size=max_inflight,
            max_batch_tokens=10000,
        )
    )
    service = SchedulerService(
        batcher,
        admission,
        QueueConfig(
            max_wait_ms=5000,
            estimated_service_s=estimated_service_s,
            dispatch_interval_ms=1,
            max_queue_depth=max_queue_depth,
        ),
        replica_free_kv_provider=replica_free_kv_provider,
    )
    service.start()
    return service, admission


def test_queue_waits_for_release():
    """在飞满时队列等待，而不是立刻 429；release 后放行。"""
    service, admission = _service()
    try:
        first = service.submit({}, priority=1, est_tokens=10)
        assert first.wait(1.0).allowed is True

        second = service.submit({}, priority=1, est_tokens=10)
        time.sleep(0.05)
        assert second.done is False  # 还在队列里等

        admission.release(1)
        outcome = second.wait(1.0)

        assert outcome.allowed is True
        assert outcome.wait_ms >= 30.0
        admission.release(1)
    finally:
        service.stop()


def test_queue_rejects_when_deadline_cannot_be_met():
    """在飞占满 + deadline 太短：应该快速拒绝，而不是排到超时。"""
    service, admission = _service()
    try:
        first = service.submit({}, priority=1, est_tokens=10)
        assert first.wait(1.0).allowed is True

        second = service.submit({}, priority=1, deadline_ms=20, est_tokens=10)
        outcome = second.wait(1.0)

        assert outcome.allowed is False
        assert outcome.reason in ("deadline_exceeded", "inflight_limit")
        admission.release(1)
    finally:
        service.stop()


def test_interactive_is_admitted_before_batch():
    """交互请求优先于后台；后台不会插到交互前面。"""
    service, admission = _service()
    try:
        blocker = service.submit({}, priority=1, est_tokens=10)
        assert blocker.wait(1.0).allowed is True

        batch = service.submit({}, priority=2, deadline_ms=5000, est_tokens=10)
        interactive = service.submit({}, priority=0, deadline_ms=5000, est_tokens=10)
        time.sleep(0.02)

        admission.release(1)
        assert interactive.wait(1.0).allowed is True

        time.sleep(0.02)
        assert batch.done is False  # 交互占着唯一名额

        admission.release(0)
        assert batch.wait(1.0).allowed is True
        admission.release(2)
    finally:
        service.stop()


def test_queue_full_fails_fast():
    """队列深度满时立刻返回 queue_full，不再占内存。"""
    service, admission = _service(max_inflight=1, max_queue_depth=1)
    try:
        first = service.submit({}, priority=1, est_tokens=10)
        assert first.wait(1.0).allowed is True

        second = service.submit({}, priority=1, est_tokens=10)
        third = service.submit({}, priority=1, est_tokens=10)

        outcome = third.wait(0)
        assert outcome.allowed is False
        assert outcome.reason == "queue_full"

        admission.release(1)
        assert second.wait(1.0).allowed is True
        admission.release(1)
    finally:
        service.stop()


def test_cancel_waiting_request():
    """取消排队请求后，调度线程跳过它，不泄漏名额。"""
    service, admission = _service()
    try:
        first = service.submit({}, priority=1, est_tokens=10)
        assert first.wait(1.0).allowed is True

        second = service.submit({}, priority=1, est_tokens=10)
        time.sleep(0.02)

        outcome = service.cancel(second)

        assert outcome.allowed is False
        assert outcome.reason == "cancelled"
        assert second.done is True

        admission.release(1)
        time.sleep(0.02)
        assert admission.inflight == 0
    finally:
        service.stop()


def test_queue_uses_replica_free_kv():
    """多副本队列：按请求携带的副本名取 KV，而不是全局观测。"""
    calls = []

    def provider(name: str) -> int:
        calls.append(name)
        return 0 if name == "empty" else 1000

    service, admission = _service(replica_free_kv_provider=provider)
    try:
        blocked = service.submit(
            {},
            priority=1,
            deadline_ms=20,
            est_tokens=10,
            replica_name="empty",
        )
        outcome = blocked.wait(1.0)

        assert outcome.allowed is False
        assert "empty" in calls
        assert blocked.replica_name == "empty"

        ok = service.submit({}, priority=1, est_tokens=10, replica_name="ok")
        assert ok.wait(1.0).allowed is True
        admission.release(1)
    finally:
        service.stop()


def test_snapshot_reports_queue_and_admitted():
    """看板要能看到队列深度和累计放行数。"""
    service, admission = _service()
    try:
        queued = service.submit({}, priority=1, est_tokens=10)
        assert queued.wait(1.0).allowed is True

        snapshot = service.snapshot()

        assert snapshot["admitted"] == 1
        assert snapshot["queue_depth"] == 0
        assert snapshot["wait_ms_max"] >= 0.0

        admission.release(1)
    finally:
        service.stop()
