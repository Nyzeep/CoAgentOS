"""准入控制的边界测试。

重点验证三件事：
    1. 拒绝时不能改变任何状态（否则会漏名额）；
    2. 放行后必须能配对 release；
    3. 令牌桶按时间补充，而不是永远冻结在初始值。
"""

import pytest

from hive.kernel.admission import (
    AdmissionConfig,
    AdmissionController,
    TokenBucket,
)


def test_token_bucket_allows_burst_then_blocks():
    """初始装满：第一次能过，紧接着第二次被限流。"""
    bucket = TokenBucket(rate_per_s=1.0, burst=1.0)

    assert bucket.try_acquire(now=0.0) is True
    assert bucket.try_acquire(now=0.0) is False


def test_token_bucket_refills_over_time():
    """时间推进 1 秒后，补充 1 个令牌。"""
    bucket = TokenBucket(rate_per_s=1.0, burst=2.0)
    assert bucket.try_acquire(now=0.0) is True
    assert bucket.try_acquire(now=0.0) is True
    assert bucket.try_acquire(now=0.0) is False

    # 过了 1 秒，桶里应该补回 1 个。
    assert bucket.try_acquire(now=1.0) is True


def test_admission_allows_and_release():
    """正常放行后 inflight 加一，release 后减一。"""
    ctl = AdmissionController(AdmissionConfig(max_inflight=2, min_free_kv_blocks=10, rate_per_s=100))

    decision = ctl.try_admit(est_tokens=100, free_kv_blocks=1000)
    assert decision.allowed is True
    assert ctl.inflight == 1

    ctl.release()
    assert ctl.inflight == 0


def test_admission_rejects_when_inflight_full():
    """在途数达到上限时拒绝，且不消耗令牌。"""
    ctl = AdmissionController(AdmissionConfig(max_inflight=1, min_free_kv_blocks=10, rate_per_s=100))

    assert ctl.try_admit(100, 1000).allowed is True
    decision = ctl.try_admit(100, 1000)

    assert decision.allowed is False
    assert decision.reason == "inflight_limit"
    assert ctl.inflight == 1


def test_admission_rejects_when_kv_low():
    """KV 空闲块低于阈值时拒绝。"""
    ctl = AdmissionController(AdmissionConfig(max_inflight=4, min_free_kv_blocks=100, rate_per_s=100))

    decision = ctl.try_admit(100, free_kv_blocks=99)

    assert decision.allowed is False
    assert decision.reason == "kv_low"
    assert ctl.inflight == 0


def test_admission_rejects_when_rate_limited():
    """令牌桶空时拒绝，且不增加 inflight。"""
    ctl = AdmissionController(
        AdmissionConfig(max_inflight=10, min_free_kv_blocks=0, rate_per_s=1, burst=1)
    )

    first = ctl.try_admit(100, 1000, now=0.0)
    second = ctl.try_admit(100, 1000, now=0.0)

    assert first.allowed is True
    assert second.allowed is False
    assert second.reason == "rate_limited"
    assert ctl.inflight == 1


def test_release_twice_raises():
    """重复释放是编程错误，必须报错而不是把计数减成负数。"""
    ctl = AdmissionController(AdmissionConfig(max_inflight=1, min_free_kv_blocks=0, rate_per_s=100))
    assert ctl.try_admit(100, 1000).allowed is True
    ctl.release()

    with pytest.raises(RuntimeError):
        ctl.release()


def test_invalid_config_rejected():
    """明显不合理的配置在构造时就要暴露。"""
    with pytest.raises(ValueError):
        AdmissionConfig(max_inflight=0).validate()
    with pytest.raises(ValueError):
        AdmissionConfig(min_free_kv_blocks=-1).validate()
