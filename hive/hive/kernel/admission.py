"""准入控制：在请求进入模型副本之前，先决定"收不收"。

为什么需要它
------------
没有准入的系统在过载时表现最差：队列越堆越长、延迟无限上升、
每个请求都超时，但 GPU 一直在做无用功。操作系统里这叫"缺页抖动"，
数据库里叫"连接池打满"，推理服务里叫"排队雪崩"。

准入控制的目标不是"尽量多收"，而是：
    在系统还能满足 SLO 的范围内接收请求，超出就快速失败（带 retry_after），
    让调用方降级或重试，而不是一起烂在队列里。

三个判据（按检查成本从低到高）
------------------------------
1. 在途请求数：最粗的闸门，防止线程/连接把内存打爆；
2. KV 空闲块：显存侧的硬约束，低于阈值再收请求只会触发抢占或 OOM；
3. 令牌桶：平滑请求速率，防止瞬时突发。

本模块是纯逻辑：不读真实 GPU、不发送 HTTP。调用方把观测值（free_kv_blocks）
传进来，这样测试可以精确构造"KV 只剩 3 块"这种边界。
"""

from __future__ import annotations

# dataclass：配置和决策结果都用它，少写样板代码。
from dataclasses import dataclass
# perf_counter：令牌桶补充令牌时用单调时钟，避免系统时间回拨导致"负时间"。
import time


@dataclass
class TokenBucket:
    """令牌桶限流器。

    原理
    ----
    桶里最多存 burst 个令牌，按 rate_per_s 的速度持续补充。
    每个请求取走 1 个；取不到就拒绝。
    它允许短时突发（桶里攒下的令牌），但长期速率被 rate 限制。

    字段说明
    --------
    rate_per_s : float
        每秒补充多少令牌，等于允许的长期请求速率。
    burst : float
        桶容量，等于允许的最大瞬时突发量。
    """

    rate_per_s: float
    burst: float

    def __post_init__(self) -> None:
        """初始化内部状态。

        为什么不在字段上直接写默认值：
            _tokens 和 _last 是运行期状态，不属于配置；
            放进字段会让 dataclass 的 repr/比较也带上它们，容易误导。
        """
        if self.rate_per_s <= 0:
            raise ValueError("rate_per_s 必须 > 0")
        if self.burst <= 0:
            raise ValueError("burst 必须 > 0")

        # 初始装满：服务刚启动时允许一次突发，符合"冷启动不惩罚"的直觉。
        self._tokens = float(self.burst)
        self._last = time.perf_counter()

    def try_acquire(self, amount: float = 1.0, now: float | None = None) -> bool:
        """尝试取走 amount 个令牌。

        参数
        ----
        amount : float
            本次消耗的令牌数；请求限流通常用 1。
        now : float | None
            当前时间（perf_counter 秒）；None 用真实时间。测试可注入。

        返回
        ----
        bool
            True 表示放行（令牌已扣除）；False 表示限流。
        """
        if amount <= 0:
            raise ValueError("amount 必须 > 0")

        current = time.perf_counter() if now is None else now

        # 按经过的时间补充令牌；min 保证不超过桶容量。
        elapsed = max(0.0, current - self._last)
        self._tokens = min(self.burst, self._tokens + elapsed * self.rate_per_s)
        self._last = current

        if self._tokens < amount:
            return False

        self._tokens -= amount
        return True


@dataclass(frozen=True)
class AdmissionConfig:
    """准入阈值。

    字段说明
    --------
    max_inflight : int
        允许同时在途的最大请求数。应接近"引擎能真正并行处理的请求数"，
        而不是线程池大小；设太大等于没有闸门。
        当前值 12 来自 2026-12-07 的 T4 + Qwen3-8B GPTQ-Int4 M0 扫描：
        吞吐平台在并发 16，按 `docs/M0-Baseline.md` 取 80% 后向下取整。
    min_free_kv_blocks : int
        低于这个空闲块数就拒绝新请求，给在途请求留出解码空间。
        当前值 299 来自同一次 M0：vLLM 报告 2987 个 GPU KV block，
        按手册预留 10% 后向上取整，避免余量被向下误差吃掉。
    rate_per_s : float
        长期请求速率上限。
    burst : float
        瞬时突发上限。
    """

    max_inflight: int = 12
    min_free_kv_blocks: int = 299
    rate_per_s: float = 32.0
    burst: float = 64.0

    def validate(self) -> None:
        """检查阈值是否合理。"""
        if self.max_inflight < 1:
            raise ValueError("max_inflight 必须 >= 1")
        if self.min_free_kv_blocks < 0:
            raise ValueError("min_free_kv_blocks 不能为负")
        if self.rate_per_s <= 0:
            raise ValueError("rate_per_s 必须 > 0")
        if self.burst < 1:
            raise ValueError("burst 必须 >= 1")


@dataclass(frozen=True)
class AdmissionDecision:
    """一次准入判定的结果。

    字段说明
    --------
    allowed : bool
        是否放行。
    reason : str
        放行时为 "ok"；拒绝时为具体原因，调用方可以据此返回不同的 retry_after。
    """

    allowed: bool
    reason: str


class AdmissionController:
    """把三个判据串起来的准入控制器。

    用法：

        ctl = AdmissionController(AdmissionConfig())
        decision = ctl.try_admit(est_tokens=512, free_kv_blocks=8000)
        if decision.allowed:
            try:
                run()
            finally:
                ctl.release()      # 必须保证释放，否则闸门会越来越紧

    为什么 release 要单独调用：
        准入只负责"开门"，不负责"关门"；执行层可能在另一个线程里结束，
        用 with 包住会强迫执行同步完成，不适合流式/异步场景。
    """

    def __init__(self, config: AdmissionConfig | None = None) -> None:
        """构造控制器。

        参数
        ----
        config : AdmissionConfig | None
            阈值配置；None 用默认值。
        """
        self.config = config or AdmissionConfig()
        self.config.validate()

        self._inflight = 0
        self._bucket = TokenBucket(self.config.rate_per_s, self.config.burst)

    @property
    def inflight(self) -> int:
        """当前在途请求数（只读）。"""
        return self._inflight

    def try_admit(
        self,
        est_tokens: int,
        free_kv_blocks: int,
        now: float | None = None,
    ) -> AdmissionDecision:
        """判断一个请求能不能进入执行层。

        参数
        ----
        est_tokens : int
            预估 token 数。当前版本不按它缩放配额，保留参数是为了
            以后支持"大请求少放几个"的加权准入。
        free_kv_blocks : int
            引擎当前空闲 KV 块数，由调用方从引擎指标里读。
        now : float | None
            当前时间，测试可注入。

        返回
        ----
        AdmissionDecision
            allowed=True 时已经把 inflight 加一，调用方必须配对 release()。

        检查顺序
        --------
        先查在途数（最便宜），再查 KV（次便宜），最后扣令牌（会改状态）。
        顺序反了会出现"令牌扣了但请求没放行"的浪费。
        """
        if self._inflight >= self.config.max_inflight:
            return AdmissionDecision(False, "inflight_limit")

        if free_kv_blocks < self.config.min_free_kv_blocks:
            # KV 不够时直接拒绝：继续收请求只会让引擎抢占或 OOM。
            return AdmissionDecision(False, "kv_low")

        if not self._bucket.try_acquire(1.0, now):
            return AdmissionDecision(False, "rate_limited")

        self._inflight += 1
        return AdmissionDecision(True, "ok")

    def release(self) -> None:
        """请求结束时调用，归还一个在途名额。

        失败行为
        --------
        在途数为 0 时再 release 会抛 RuntimeError。
        这是编程错误（重复释放），静默减成负数会让闸门永久变松。
        """
        if self._inflight <= 0:
            raise RuntimeError("release() 调用次数多于 try_admit() 成功次数")
        self._inflight -= 1
