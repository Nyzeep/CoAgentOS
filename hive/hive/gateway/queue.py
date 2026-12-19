"""网关内部排队：能赶上 deadline 就等，赶不上才拒。

为什么需要第二层队列
--------------------
MVP 网关是"准入不过就 429"。这在突发流量下保护了引擎，但会把本来
再等 300ms 就能完成的请求也拒掉。队列版把判断改成：

    1. 请求先进入网关队列（按优先级/到达顺序）；
    2. 调度线程每次取一小批，逐个 `try_admit`；
    3. 放行 → 通知 HTTP 线程去转发；
    4. 在飞满 → 如果 deadline 还够，就放回队首继续等；
    5. deadline 不够 → 429，让调用方降级/重试。

关键取舍
--------
`estimated_service_s` 是"一个请求大概要跑多久"的粗估（M0 c=16 约 12s）。
它只用于判断"现在排队还来不来得及"，不参与准入本身。估得保守一点，
宁可早拒，也不要把请求拖到 deadline 之后才失败——后者会浪费 GPU 算力。
"""

from __future__ import annotations

# itertools.count：给每个排队请求生成递增 ID。
import itertools
# threading：调度线程、请求完成事件、统计锁。
import threading
# time.perf_counter：单调时钟，deadline/等待时间都用它。
import time
# dataclass：配置、结果、统计都用它，少写样板代码。
from dataclasses import dataclass, field
# Callable：free_kv_blocks 的注入类型。
from typing import Callable

from hive.kernel.admission import AdmissionController
from hive.kernel.scheduler import AdaptiveBatcher, ModelRequest, Priority


@dataclass(frozen=True)
class QueueConfig:
    """网关队列的参数。

    字段说明
    --------
    max_wait_ms : float
        没有 `X-Hive-Deadline-Ms` 时的默认最长排队时间。
        30s 的依据：sysdoctor 一次分析类子任务在 c=8 约 29s，
        再长就应该让调用方降级，而不是继续占着队列。
    estimated_service_s : float
        没有 `max_tokens` 时的兜底服务时间（秒）。
        M0 c=16 的 128 token E2E 约 11.8s，取 12s。
        注意：真实 sysdoctor 是 600 token 输出，c=16 约 52s；
        固定 12s 会低估，所以正常请求改用 `estimate_service_s(max_tokens)`。
    ttft_ms : float
        该并发档位下的首 token 延迟（毫秒）。M0 c=16 的 P50 TTFT≈374ms，
        取 400ms 作为保守起点。换模型/换引擎/换并发都要重测。
    tpot_ms : float
        每个输出 token 的解码时间（毫秒）。M0 c=16 的 TPOT≈84.6ms，
        取 84ms。它决定“600 token 输出”为什么会是 50s 量级。
    dispatch_interval_ms : float
        调度线程的轮询间隔。5ms 比 T4 的单步（24–85ms）小一个量级，
        不会成为额外延迟，又不会空转烧 CPU。
    max_queue_depth : int
        网关内最多允许多少个请求排队。超过就 `queue_full` 快速失败，
        防止进程内存被无限增长的队列打爆。
    """

    max_wait_ms: float = 30000.0
    estimated_service_s: float = 12.0
    ttft_ms: float = 400.0
    tpot_ms: float = 84.0
    dispatch_interval_ms: float = 5.0
    max_queue_depth: int = 256

    def validate(self) -> None:
        """检查参数；不合法抛 ValueError。"""
        if self.max_wait_ms <= 0:
            raise ValueError("max_wait_ms 必须 > 0")
        if self.estimated_service_s <= 0:
            raise ValueError("estimated_service_s 必须 > 0")
        if self.ttft_ms < 0:
            raise ValueError("ttft_ms 不能为负")
        if self.tpot_ms <= 0:
            raise ValueError("tpot_ms 必须 > 0")
        if self.dispatch_interval_ms <= 0:
            raise ValueError("dispatch_interval_ms 必须 > 0")
        if self.max_queue_depth < 1:
            raise ValueError("max_queue_depth 必须 >= 1")

    def estimate_service_s(self, max_tokens: int) -> float:
        """按输出长度估算一个请求的服务时间（秒）。

        参数
        ----
        max_tokens : int
            请求体里的输出上限；<=0 表示未知，退回 `estimated_service_s`。

        返回
        ----
        float
            估算秒数。公式是纯线性模型：`TTFT + 输出 token 数 × TPOT`。
            它忽略了输入长度对 prefill 的影响，所以长 prompt 场景仍偏乐观；
            但比固定 12s 更接近真实，足够回答“现在排队还来不来得及”。

        为什么不用 `est_tokens`：
            `est_tokens` 是输入 + 输出，而 TPOT 只作用于输出。
            用总 token 乘 TPOT 会把输入重复计费，600 token 输出会被估成
            更大；用 max_tokens 语义更清楚。
        """
        if max_tokens <= 0:
            return self.estimated_service_s
        return (self.ttft_ms + max_tokens * self.tpot_ms) / 1000.0


@dataclass(frozen=True)
class QueueOutcome:
    """一个排队请求的最终结果。

    字段说明
    --------
    allowed : bool
        True 表示已经拿到准入名额，调用方去转发；False 表示拒绝。
    reason : str
        ok / deadline_exceeded / queue_full / cancelled / shutting_down /
        timeout，或 AdmissionDecision 的拒绝原因。
    retry_after_ms : int
        仅拒绝时有意义；网关写进 Retry-After。
    wait_ms : float
        从入队到放行的等待时间（毫秒），仅放行时有意义。
    """

    allowed: bool
    reason: str
    retry_after_ms: int = 0
    wait_ms: float = 0.0


@dataclass
class QueuedRequest:
    """一次排队中的请求，HTTP 线程和调度线程通过它交接结果。

    状态机
    ------
        waiting → allowed（拿到名额）
        waiting → rejected（deadline/queue_full/cancelled/...）
        waiting → cancelled（客户端超时/断开）

    为什么用 Event 而不是 Condition：
        每个请求只等一次结果，Event 的语义更窄、更不容易写错；
        `wait(timeout)` 还能顺便兜住"调度线程挂掉"的极端情况。
    """

    request_id: str
    model_request: ModelRequest
    payload: dict
    submitted_at: float
    deadline_at: float
    replica_name: str = ""
    _event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _outcome: QueueOutcome | None = None
    _cancelled: bool = False

    def resolve(self, outcome: QueueOutcome) -> bool:
        """写入最终结果并唤醒等待线程；重复 resolve 只认第一次。

        返回
        ----
        bool
            True 表示本次写入生效；False 表示已经有结果（例如刚好被 cancel），
            调用方需要据此处理"名额已拿到但请求已取消"的竞态。
        """
        with self._lock:
            if self._outcome is not None:
                return False
            self._outcome = outcome
            self._event.set()
            return True

    def cancel(self) -> None:
        """标记取消；如果还没出结果，立即以 cancelled 结束。"""
        with self._lock:
            self._cancelled = True
            if self._outcome is None:
                self._outcome = QueueOutcome(False, "cancelled")
                self._event.set()

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def done(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout_s: float | None = None) -> QueueOutcome:
        """阻塞等待结果；超时返回 timeout，不修改内部状态。

        参数
        ----
        timeout_s : float | None
            最长等待秒数；None 表示一直等。
        """
        self._event.wait(timeout_s)
        with self._lock:
            return self._outcome or QueueOutcome(False, "timeout")


@dataclass
class QueueStats:
    """队列侧统计，和网关 HTTP 统计分开看。"""

    admitted: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    wait_ms_max: float = 0.0
    wait_ms_total: float = 0.0
    wait_count: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def record(self, outcome: QueueOutcome) -> None:
        with self._lock:
            if outcome.allowed:
                self.admitted += 1
                self.wait_ms_total += outcome.wait_ms
                self.wait_count += 1
                self.wait_ms_max = max(self.wait_ms_max, outcome.wait_ms)
            else:
                self.rejected[outcome.reason] = self.rejected.get(outcome.reason, 0) + 1

    def snapshot(self) -> dict:
        with self._lock:
            average = self.wait_ms_total / self.wait_count if self.wait_count else 0.0
            return {
                "admitted": self.admitted,
                "rejected": dict(self.rejected),
                "wait_ms_max": self.wait_ms_max,
                "wait_ms_avg": average,
            }


def _max_tokens_from_payload(payload: dict) -> int:
    """从 OpenAI 请求体里取输出上限，取不到时返回 0。

    参数
    ----
    payload : dict
        原始请求体；`max_tokens` 可能是 int、字符串或 None。

    返回
    ----
    int
        至少 1 的输出 token 上限；缺失或非法时返回 0，
        让 `QueueConfig.estimate_service_s(0)` 退回固定的兜底值。

    为什么缺失时不默认 128：
        不是所有调用方都会写 max_tokens；如果强行按 128 估，
        原本用 `estimated_service_s=0.5` 做快速测试的部署会突然
        被估成 11s，行为变化太大。缺失时沿用调用方显式配置的兜底值，
        语义更稳定。

    为什么不让调用方传：队列里的 `ModelRequest` 只存了 est_tokens，
    没有保留 max_tokens。这里从 payload 现取，避免再改 ModelRequest 的
    公共字段；请求体本来就在手边，取一次是 O(1)。
    """
    value = payload.get("max_tokens") if isinstance(payload, dict) else None
    if value is None:
        return 0
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 0


class SchedulerService:
    """把 `AdaptiveBatcher` 和 `AdmissionController` 串起来的网关调度器。

    谁产出：网关启动时创建并 `start()`。
    谁消费：HTTP handler 调 `submit()` 拿 `QueuedRequest`，等它的结果。
    """

    def __init__(
        self,
        batcher: AdaptiveBatcher,
        admission: AdmissionController,
        config: QueueConfig | None = None,
        free_kv_provider: Callable[[], int] | None = None,
        replica_free_kv_provider: Callable[[str], int] | None = None,
    ) -> None:
        """构造调度器，此时**还没有开始调度**。

        参数
        ----
        batcher : AdaptiveBatcher
            优先级队列 + 出队规则；由调用方保证 `max_batch_size` 不超过
            准入的 `max_inflight`（网关启动时会校验）。
        admission : AdmissionController
            真正的放行判断；必须线程安全（M1 已加锁）。
        config : QueueConfig | None
            队列参数；None 用默认值。
        free_kv_provider : Callable[[], int] | None
            单副本模式下返回当前空闲 KV 块；None 时用一个很大的值。
        replica_free_kv_provider : Callable[[str], int] | None
            多副本模式下按副本名返回空闲块；请求带 `replica_name` 时优先用它。
        """
        self.batcher = batcher
        self.admission = admission
        self.config = config or QueueConfig()
        self.config.validate()
        self._free_kv = free_kv_provider or (lambda: 1_000_000_000)
        self._replica_free_kv = replica_free_kv_provider

        self._requests: dict[str, QueuedRequest] = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._counter = itertools.count()
        self.stats = QueueStats()

    # ── 生命周期 ──────────────────────────────────────────────────────

    def start(self) -> None:
        """启动调度线程；重复调用不会起第二个。"""
        if self._thread is not None and self._thread.is_alive():
            return

        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """停止调度线程，并把还在排队的请求标记为 shutting_down。"""
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

        with self._lock:
            pending = list(self._requests.values())
            self._requests.clear()
        for request in pending:
            request.resolve(QueueOutcome(False, "shutting_down"))

    # ── 提交 / 取消 ───────────────────────────────────────────────────

    def submit(
        self,
        payload: dict,
        priority: int = 1,
        deadline_ms: float | None = None,
        est_tokens: int = 256,
        replica_name: str = "",
    ) -> QueuedRequest:
        """把一个请求放进队列，返回可等待的句柄。

        参数
        ----
        payload : dict
            OpenAI 兼容请求体，原样交给转发层。
        priority : int
            0=interactive / 1=normal / 2=batch。
        deadline_ms : float | None
            客户端给的相对 deadline（毫秒）；None 用 `config.max_wait_ms`。
        est_tokens : int
            预估 token 数，用于 KV 闸门与 token 桶。
        replica_name : str
            多副本模式下选中的副本名；空串表示单副本，用全局 KV 观测。

        返回
        ----
        QueuedRequest
            调用方用 `wait()` 拿最终结果。队列满时返回一个已经 resolve 的
            句柄（reason="queue_full"），调用方不需要特判。
        """
        now = time.perf_counter()

        with self._lock:
            if self.batcher.pending_count() >= self.config.max_queue_depth:
                request_id = f"q{next(self._counter)}"
                queued = QueuedRequest(
                    request_id=request_id,
                    model_request=ModelRequest(request_id=request_id, payload=payload),
                    payload=payload,
                    submitted_at=now,
                    deadline_at=now,
                    replica_name=replica_name,
                )
                queued.resolve(QueueOutcome(False, "queue_full", retry_after_ms=100))
                return queued

            request_id = f"q{next(self._counter)}"
            wait_s = (
                self.config.max_wait_ms / 1000.0
                if deadline_ms is None
                else max(0.0, float(deadline_ms) / 1000.0)
            )
            deadline_at = now + wait_s

            model_request = ModelRequest(
                request_id=request_id,
                priority=Priority(int(priority)),
                est_tokens=max(1, int(est_tokens)),
                enqueue_at=now,
                deadline_at=deadline_at,
                payload=payload,
            )
            queued = QueuedRequest(
                request_id=request_id,
                model_request=model_request,
                payload=payload,
                submitted_at=now,
                deadline_at=deadline_at,
                replica_name=replica_name,
            )
            self._requests[request_id] = queued
            self.batcher.submit(model_request)

        self._wake.set()
        return queued

    def cancel(self, queued: QueuedRequest) -> QueueOutcome:
        """取消一个还在排队的请求（客户端超时/断开时调用）。

        返回
        ----
        QueueOutcome
            取消后的实际结果。存在一种竞态：调用 cancel 的同时调度线程
            刚好放行了它。这时 `queued.cancel()` 不会覆盖已有的 allowed，
            返回值仍是 allowed——调用方必须据此继续转发并 release，
            否则会永久漏掉一个在飞名额。
        """
        with self._lock:
            self._requests.pop(queued.request_id, None)

        # 如果调度线程刚好已经给出结果，cancel 不会覆盖它；
        # 这时统计已经由 _finish 记过，不能再记一次。
        already_done = queued.done
        queued.cancel()
        outcome = queued.wait(0)
        if not already_done:
            self.stats.record(outcome)
        return outcome

    # ── 调度循环 ──────────────────────────────────────────────────────

    def _loop(self) -> None:
        """调度线程主循环：出队 → 准入 → 放行/重排。

        注意：`AdaptiveBatcher` 内部是普通 deque，不是线程安全的。
        HTTP 线程会在 `submit()` 里入队，调度线程会出队/重排，
        两者必须用同一把 `self._lock` 串行化；否则 deque 在扩容/收缩时
        可能丢请求或抛 IndexError。
        """
        while not self._stop.is_set():
            with self._lock:
                batch = self.batcher.next_batch()
            if not batch:
                self._wake.wait(self.config.dispatch_interval_ms / 1000.0)
                self._wake.clear()
                continue

            blocked = self._dispatch(batch)
            if blocked:
                # 队头被在飞上限挡住：等一个调度间隔再试，避免 100% CPU 空转。
                self._wake.wait(self.config.dispatch_interval_ms / 1000.0)
                self._wake.clear()

    def _dispatch(self, batch: list[ModelRequest]) -> bool:
        """处理一批请求；返回 True 表示"队头被挡住，需要稍后再试"。

        顺序很重要：一旦某个请求因为容量不足被重排，它后面的请求也必须
        一起重排，否则低优先级请求会越过它先跑，破坏同优先级 FIFO。
        """
        for index, model_request in enumerate(batch):
            with self._lock:
                queued = self._requests.get(model_request.request_id)

            # 请求可能被 cancel() 移除了；跳过即可，不用报错。
            if queued is None:
                continue

            now = time.perf_counter()

            # 1. 已经错过 deadline：直接拒，不再浪费一次准入判断。
            if now >= model_request.deadline_at:
                self._finish(queued, QueueOutcome(False, "deadline_exceeded"))
                continue

            # 多副本模式下按选中的副本取空闲块；否则用全局观测。
            if queued.replica_name and self._replica_free_kv is not None:
                free_kv_blocks = self._replica_free_kv(queued.replica_name)
            else:
                free_kv_blocks = self._free_kv()

            decision = self.admission.try_admit(
                est_tokens=model_request.est_tokens,
                free_kv_blocks=free_kv_blocks,
                priority=int(model_request.priority),
            )

            if decision.allowed:
                wait_ms = (time.perf_counter() - model_request.enqueue_at) * 1000.0
                self._finish(
                    queued,
                    QueueOutcome(True, "ok", wait_ms=wait_ms),
                )
                continue

            # 2. 现在放不进去，先看"再等下去还来不来得及"。
            #    用请求自己的 max_tokens 估算，而不是固定 12s：
            #    sysdoctor 的 600 token 输出在 c=16 约 52s，固定 12s 会误判“来得及”，
            #    放行后必然超过 deadline，白烧 GPU。
            estimated_service_s = self.config.estimate_service_s(
                _max_tokens_from_payload(queued.payload)
            )
            if time.perf_counter() + estimated_service_s > model_request.deadline_at:
                self._finish(
                    queued,
                    QueueOutcome(
                        False,
                        decision.reason,
                        retry_after_ms=decision.retry_after_ms,
                    ),
                )
                continue

            # 3. 还来得及：当前请求和它后面的请求一起放回队首，保持 FIFO。
            #    逐个 appendleft 会把 [A,B,C] 变成 [C,B,A]，因此必须反向回放。
            with self._lock:
                for pending in reversed(batch[index:]):
                    self.batcher.requeue(pending)
            return True

        return False

    def _finish(self, queued: QueuedRequest, outcome: QueueOutcome) -> None:
        """移除映射、唤醒 HTTP 线程、记统计。

        竞态处理：
            调度线程可能先读到 waiting，随后 HTTP 线程 cancel 了它；
            这时 `try_admit` 已经成功、名额也扣了，但 resolve 会被拒绝
            （已有 cancelled 结果）。如果不在这里 release，名额会永久泄漏。
        """
        with self._lock:
            self._requests.pop(queued.request_id, None)

        accepted = queued.resolve(outcome)
        if not accepted:
            if outcome.allowed:
                self.admission.release(int(queued.model_request.priority))
            return

        self.stats.record(outcome)

    def snapshot(self) -> dict:
        """返回队列看板：深度 + 放行/拒绝 + 等待时间。"""
        with self._lock:
            batcher = self.batcher.snapshot()
        stats = self.stats.snapshot()
        return {
            "queue_depth": batcher["total"],
            "batcher": batcher,
            **stats,
        }
