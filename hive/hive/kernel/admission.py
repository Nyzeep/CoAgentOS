"""准入控制：在请求进入模型副本之前，先决定"收不收"。

为什么需要它
------------
没有准入的系统在过载时表现最差：队列越堆越长、延迟无限上升、
每个请求都超时，但 GPU 一直在做无用功。操作系统里这叫"缺页抖动"，
数据库里叫"连接池打满"，推理服务里叫"排队雪崩"。

准入控制的目标不是"尽量多收"，而是：
    在系统还能满足 SLO 的范围内接收请求，超出就快速失败（带 retry_after），
    让调用方降级或重试，而不是一起烂在队列里。

五个判据（按检查成本从低到高）
------------------------------
1. 总在途请求数：最粗的闸门，防止线程/连接把内存打爆；
2. 分类在途请求数：给交互/后台各自留出配额，避免一种流量把另一种饿死；
3. KV 空闲块：显存侧的硬约束，低于阈值再收请求只会触发抢占或 OOM；
4. 请求令牌桶：平滑请求速率（按"个"计费），防止瞬时突发；
5. token 令牌桶：平滑 token 吞吐（按 est_tokens 计费），
   因为长请求和短请求吃掉的算力差几十倍，只按个数限流等于没限。

本模块是纯逻辑：不读真实 GPU、不发送 HTTP。调用方把观测值（free_kv_blocks）
传进来，这样测试可以精确构造"KV 只剩 3 块"这种边界。
"""

from __future__ import annotations

# dataclass：配置和决策结果都用它，少写样板代码。
from dataclasses import dataclass
# functools.wraps：给同步装饰器保留原函数名/docstring，报错时更容易定位。
import functools
# math：标准库数学模块，本文件只用到 ceil（向上取整）。
#   为什么必须向上取整：KV 块是显存的最小分配单位，est_tokens=17、block_size=16
#   时真实占用是 2 块；用 int() 截断成 1 块会让准入放行一个装不下的请求，
#   代价是运行时抢占甚至 OOM，比"多拒一个"严重得多。
import math
# perf_counter：令牌桶补充令牌时用单调时钟，避免系统时间回拨导致"负时间"。
import time
# threading：网关会有多个 HTTP/调度线程同时调用 try_admit / release，
#   计数和令牌桶必须串行化，否则会出现"放行了 13 个但上限是 12"这种竞态。
import threading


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

    def time_until(self, amount: float = 1.0, now: float | None = None) -> float:
        """估算"还要等多久才攒够 amount 个令牌"，单位秒。

        为什么单独有这个函数：
            被限流时调用方需要回一个 Retry-After，而不是让客户端盲目重试。
            上面的 try_acquire 只能回答"行不行"，答不了"多久以后行"。

        参数
        ----
        amount : float
            想取走的令牌数；必须 > 0，否则抛 ValueError。
        now : float | None
            当前时间（perf_counter 秒）；None 用真实时间。

        返回
        ----
        float
            秒数；令牌已经够时返回 0.0（不需等待）。

        状态
        ----
            只读：用局部变量算"补充后有多少令牌"，不写回 _tokens / _last。
            不这么写会怎样：一次纯粹的"查询"会顺手把桶的时间基准推到 now，
            把本该补上的令牌吞掉，限流会比配置更严（这是很难查的 bug）。
        """
        if amount <= 0:
            raise ValueError("amount 必须 > 0")

        current = time.perf_counter() if now is None else now

        elapsed = max(0.0, current - self._last)
        # 局部变量：这里是"假如现在补充会得到多少"，而不是真的补充。
        available = min(self.burst, self._tokens + elapsed * self.rate_per_s)

        if available >= amount:
            return 0.0
        # 缺口除以补充速度就是等待时间；rate_per_s > 0 已在 __post_init__ 里保证。
        return (amount - available) / self.rate_per_s


# 优先级下标 → 名字。下标就是协议里的数字（0/1/2），名字只用于日志和快照键名。
# 用元组而不是字典：顺序固定、可以用 enumerate 直接得到下标，且不可被误改。
_PRIORITY_NAMES: tuple[str, str, str] = ("interactive", "normal", "batch")


def _synchronized(method):
    """把方法体包进 `self._lock` 的装饰器。

    为什么需要它：
        网关有多个线程同时调 `try_admit` / `release`；如果"检查在飞数 →
        检查 KV → 扣令牌 → 计数"这几步不原子，两个线程可能同时看到
        `inflight=11`（上限 12）并都放行，最后变成 13。

    为什么不用 `with self._lock` 手动包：
        `try_admit` 有多个 return 分支，手动缩进容易漏掉某一条；
        装饰器只写一次，所有 return 都在锁内。

    注意：被装饰的方法里不能再调用另一个被装饰的方法（普通 Lock 不可重入）。
        本文件里 `release()` 不再调用 `snapshot()`，就是为了避免自锁。
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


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
        长期请求速率上限（按"个"计费）。
    burst : float
        瞬时突发上限。

    ── 分类配额（M0 实测后新增）──
    max_inflight_interactive : int
        交互请求（priority=0）的独立在途上限；0 表示不单独限制，
        只受 max_inflight 约束。取值依据：交互请求延迟敏感，但单个就够占住
        一个 decode 槽位，所以通常设成 max_inflight 的一半左右。
    max_inflight_batch : int
        后台请求（priority=2）的独立在途上限；0 表示不单独限制。
        为什么要限：后台任务往往是长输出，留一堆在飞会把 KV 吃掉，
        让交互请求排队——用户能感知的抖动就是这么来的。

    ── KV 侧（M0 实测后新增）──
    total_kv_blocks : int
        引擎 KV cache 的总块数；0 表示未知（只按 min_free_kv_blocks 判）。
        >0 时保留量改为 max(min_free_kv_blocks, ceil(total * kv_reserve_ratio))，
        这样换机型不用手调绝对阈值。
    kv_reserve_ratio : float
        保留比例，取值 [0, 1)。0.10 的依据：M0 实测单个解码请求约吃 1%~2% 的块，
        留 10% 能容纳 5~8 个在途请求的增量分配，又不至于把并发压太死。
    block_size : int
        一个 KV 块能装多少个 token，必须和引擎的 --block-size 一致（默认 16，
        是 vLLM 的常见配置）。填错的后果：need 算少 → 放行了装不下的请求。
    token_rate_per_s : float
        token 桶的补充速度（token/秒）；0 表示关闭 token 桶（只用请求桶）。
        依据：M0 实测单卡持续吞吐量级，按"长期吞吐的 80%"设比较稳。
    token_burst : float
        token 桶容量；必须 >= 单个请求的最大 est_tokens，否则长请求永远进不来。
    default_retry_after_ms : int
        非限流类拒绝（在途满、KV 低）时给客户端的建议重试毫秒数。
        200ms 的依据：在途请求的 P50 剩余执行时间在这个量级；
        给小了客户端会空转重试，给大了会把突发流量全部推到同一时刻。
    """

    max_inflight: int = 12
    min_free_kv_blocks: int = 299
    rate_per_s: float = 32.0
    burst: float = 64.0

    max_inflight_interactive: int = 0
    max_inflight_batch: int = 0

    total_kv_blocks: int = 0
    kv_reserve_ratio: float = 0.10
    block_size: int = 16

    token_rate_per_s: float = 0.0
    token_burst: float = 0.0

    default_retry_after_ms: int = 200

    def validate(self) -> None:
        """检查阈值是否合理。

        失败行为
        --------
        任一字段不合法抛 ValueError。构造控制器时调用，属于"启动即失败"，
        避免带着错配置跑起来、过载时才暴露（那时很难定位是哪个参数的问题）。
        """
        if self.max_inflight < 1:
            raise ValueError("max_inflight 必须 >= 1")
        if self.min_free_kv_blocks < 0:
            raise ValueError("min_free_kv_blocks 不能为负")
        if self.rate_per_s <= 0:
            raise ValueError("rate_per_s 必须 > 0")
        if self.burst < 1:
            raise ValueError("burst 必须 >= 1")

        # ── 分类配额：0 是"不限制"的哨兵值，所以只拒绝负数 ──
        if self.max_inflight_interactive < 0:
            raise ValueError("max_inflight_interactive 不能为负（0 表示不单独限制）")
        if self.max_inflight_batch < 0:
            raise ValueError("max_inflight_batch 不能为负（0 表示不单独限制）")

        # ── KV：total_kv_blocks=0 是"未知"，此时退回绝对阈值 ──
        if self.total_kv_blocks < 0:
            raise ValueError("total_kv_blocks 不能为负（0 表示未知）")
        if not 0 <= self.kv_reserve_ratio < 1:
            # 1.0 会把所有块都留起来，任何请求都进不来，等价于服务停摆。
            raise ValueError("kv_reserve_ratio 必须在 [0, 1) 之间")
        if self.block_size < 1:
            # 0 会让 need 的计算除零，负数在业务上无意义。
            raise ValueError("block_size 必须 >= 1")

        # ── token 桶：成对开关，避免"开了速率却没有容量"的半配置 ──
        if self.token_rate_per_s < 0:
            raise ValueError("token_rate_per_s 不能为负")
        if self.token_rate_per_s > 0 and self.token_burst <= 0:
            # token_burst=0 时桶永远是空的，所有请求都会被拒；这类配置几乎
            # 一定是手误（只填了 rate 忘了 burst），启动时就暴露比线上 0 吞吐好。
            raise ValueError("开启 token 桶（token_rate_per_s > 0）时 token_burst 必须 > 0")

        if self.default_retry_after_ms < 0:
            raise ValueError("default_retry_after_ms 不能为负")


@dataclass(frozen=True)
class AdmissionDecision:
    """一次准入判定的结果。

    字段说明
    --------
    allowed : bool
        是否放行。
    reason : str
        放行时为 "ok"；拒绝时为具体原因，调用方可以据此返回不同的 retry_after。
        取值：ok / inflight_limit / inflight_interactive / inflight_batch /
        kv_low / rate_limited / token_rate_limited。
    retry_after_ms : int
        建议调用方等多少毫秒再试；放行时恒为 0（没有"重试"这回事）。
        网关（M1）直接把它写进响应的 Retry-After 头（秒 = 本值 / 1000）。
    """

    allowed: bool
    reason: str
    retry_after_ms: int = 0


class AdmissionController:
    """把五个判据串起来的准入控制器。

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

        # 必须最先建锁：下面的属性/方法一被调用就会用它。
        self._lock = threading.Lock()
        self._inflight = 0
        # 三类在途计数，下标 = priority（0 交互 / 1 普通 / 2 后台）。
        # 用 list 而不是三个独立变量：release 和快照里可以用同一个下标访问，
        # 少一层 if/elif，也不容易漏改某一类。
        self._inflight_by_class: list[int] = [0, 0, 0]
        self._bucket = TokenBucket(self.config.rate_per_s, self.config.burst)

        # token 桶按需创建：token_rate_per_s=0 表示关闭，此时留 None，
        # 判定逻辑里用 `is not None` 跳过，比"建一个不用的桶"更明确。
        self._token_bucket: TokenBucket | None = (
            TokenBucket(self.config.token_rate_per_s, self.config.token_burst)
            if self.config.token_rate_per_s > 0
            else None
        )

        # KV 保留量在构造时算一次：config 是 frozen，total_kv_blocks 不会变，
        # 每次 try_admit 都算一遍 ceil 属于白费 CPU（准入在热路径上）。
        self._kv_reserve = max(
            self.config.min_free_kv_blocks,
            math.ceil(self.config.total_kv_blocks * self.config.kv_reserve_ratio),
        )

    # ══ 只读视图：给看板 / 网关 metrics 用，不允许外部改内部状态 ══

    @property
    @_synchronized
    def inflight(self) -> int:
        """当前在途请求数（只读）。"""
        return self._inflight

    @property
    def inflight_by_class(self) -> dict[str, int]:
        """按类别拆分的在途数快照（只读）。

        `@property` 的语法：在方法上加这个装饰器后，调用方写 `ctl.inflight_by_class`
        而不是 `ctl.inflight_by_class()`——属性访问的形式，但每次访问都会真的执行
        函数体。这里用它，是为了让外部"看起来只是读一个字段"，同时又拿不到可变引用
        （每次返回新 dict）。下面 `inflight` 用的是同一套机制，讲解放在这里。

        返回
        ----
        dict[str, int]
            interactive / normal / batch / total 四个键；total 是 controller 自己
            维护的总计数（不是三者之和的临时计算，便于自检一致性）。
        """
        return self.snapshot()

    @_synchronized
    def snapshot(self) -> dict[str, int]:
        """返回完整的在途计数快照，格式和 scheduler.snapshot() 对齐。

        为什么键名和调度器保持一致：
            网关把两者拼进同一条 metrics 记录，键名不一致会让看板要写两套映射。

        返回
        ----
        dict[str, int]
            interactive / normal / batch 为三类在途数，total 为总数。

        语法说明
        --------
            `for index, name in enumerate(seq)` 一次拿到"下标 + 元素"，
            比 `for i in range(len(seq))` 更直接；这里的下标正好是优先级数字，
            所以能同时用作 `_inflight_by_class` 的索引。
            花括号里的 `键: 值 for ...` 是字典推导式：一行生成一个 dict，
            等价于先建空 dict 再循环 `d[name] = ...`。
        """
        counts = {
            name: self._inflight_by_class[index]
            for index, name in enumerate(_PRIORITY_NAMES)
        }
        counts["total"] = self._inflight
        return counts

    # ══ 准入判定 ══

    @_synchronized
    def try_admit(
        self,
        est_tokens: int,
        free_kv_blocks: int,
        *,
        priority: int = 1,
        now: float | None = None,
    ) -> AdmissionDecision:
        """判断一个请求能不能进入执行层。

        参数
        ----
        est_tokens : int
            预估 token 数（输入 + 输出）。必须 >= 1，否则抛 ValueError：
            0 会让 KV 用量算成 0 块，等于绕过显存闸门。
            用途有两个：换算 KV 块数、token 桶按它扣费。
        free_kv_blocks : int
            引擎当前空闲 KV 块数，由调用方从引擎指标里读。
        priority : int
            0=interactive（用户在等）、1=normal（agent 常规子任务）、
            2=batch（后台巡检/评测）。其他值抛 ValueError，不静默回落成 1——
            回落会让调用方写错优先级时毫无察觉，压测数据就失真了。
        now : float | None
            当前时间，测试可注入。

        返回
        ----
        AdmissionDecision
            allowed=True 时已经把总在途数和分类在途数都加一，
            调用方必须配对 release(priority=...)。

        失败行为
        --------
        est_tokens < 1、priority 不在 0/1/2 时抛 ValueError；
        其余"拒绝"都是返回 allowed=False，不抛异常——过载是正常业务状态，
        用异常表达会让调用方写满 try/except，也会拖慢热路径。

        检查顺序
        --------
        依次为：总在飞 → 分类在飞 → KV → 请求桶 → token 桶 → 计数。
        依据是"越便宜越先查 + 会改状态的放最后"：
        前三个只看整数，两个桶会写入状态，最后才落地计数。
        顺序反了会出现"令牌扣了但请求没放行"的浪费。
        """
        if est_tokens < 1:
            raise ValueError("est_tokens 必须 >= 1")

        index = self._check_priority(priority)

        # ── 1. 总在飞闸门：防止把线程/连接和显存一起打爆 ──
        if self._inflight >= self.config.max_inflight:
            return AdmissionDecision(
                False, "inflight_limit", self.config.default_retry_after_ms
            )

        # ── 2. 分类在飞闸门：某一种流量不能长期霸占全部槽位 ──
        # 0 是哨兵值，表示"这一类不单独限制，回落到总闸门"。
        if index == 0 and self.config.max_inflight_interactive > 0:
            if self._inflight_by_class[0] >= self.config.max_inflight_interactive:
                return AdmissionDecision(
                    False, "inflight_interactive", self.config.default_retry_after_ms
                )
        if index == 2 and self.config.max_inflight_batch > 0:
            if self._inflight_by_class[2] >= self.config.max_inflight_batch:
                return AdmissionDecision(
                    False, "inflight_batch", self.config.default_retry_after_ms
                )

        # ── 3. KV 闸门：把 token 预估换算成块，再和"保留量"比较 ──
        # KV 不够时直接拒绝：继续收请求只会让引擎抢占或 OOM。
        need = math.ceil(est_tokens / self.config.block_size)
        if free_kv_blocks - need < self._kv_reserve:
            # 注意是"扣掉本请求所需之后"仍要留够保留量：
            # 只看 free >= reserve 会放过"刚好把预留吃光"的请求，
            # 在途请求随即需要新块时就要抢占，表现为延迟毛刺。
            return AdmissionDecision(
                False, "kv_low", self.config.default_retry_after_ms
            )

        # ── 4. 请求令牌桶：按"个"限速，平滑连接建立速率 ──
        if not self._bucket.try_acquire(1.0, now):
            return AdmissionDecision(
                False, "rate_limited", self._retry_after_ms(self._bucket, 1.0, now)
            )

        # ── 5. token 令牌桶：按 est_tokens 扣费 ──
        # 用 float(est_tokens)：桶里的令牌是浮点数，整数参与乘法/比较会被隐式
        # 转换，显式转一下能减少"这里到底是 int 还是 float"的疑问。
        if self._token_bucket is not None:
            charge = float(est_tokens)
            if not self._token_bucket.try_acquire(charge, now):
                # 已知取舍：上一步的请求令牌已经扣掉，这里被拒不会退还。
                # 代价是每秒钟最多多丢 rate_per_s 个请求令牌；好处是保持
                # "先便宜后贵、先不改状态"的检查顺序。token 桶拒绝本身就说明
                # 系统在过载，此时少放行的请求本来也该被拒。
                return AdmissionDecision(
                    False,
                    "token_rate_limited",
                    self._retry_after_ms(self._token_bucket, charge, now),
                )

        # ── 6. 计数：所有闸门都过了才落地，保证"拒绝了就不占名额" ──
        self._inflight += 1
        self._inflight_by_class[index] += 1
        return AdmissionDecision(True, "ok")

    @_synchronized
    def release(self, priority: int | None = None) -> None:
        """请求结束时调用，归还一个在途名额。

        参数
        ----
        priority : int | None
            0=interactive / 1=normal / 2=batch；None 表示"让控制器自己认"。
            只有一类在途时可以省略（兼容旧写法 `release()`）；
            多类同时在途时必须显式传，否则抛 ValueError。

            `X | None` 的读法：类型注解写成 `int | None` 表示"要么是 int，
            要么是 None"（Python 3.10+ 的写法，等价于老式 Optional[int]）。
            Python 运行时不强制检查它，只是给人和类型检查器看的；
            本文件顶部 `from __future__ import annotations` 让注解延迟求值，
            这样低版本解释器也不会因新写法报错。

        失败行为
        --------
        - 在途数为 0 时抛 RuntimeError（重复释放）；
        - 多类在途但 priority=None 抛 ValueError（不能猜）；
        - priority 不在 0/1/2 抛 ValueError；
        - priority 指定的那一类计数已为 0 抛 RuntimeError（释放错了类）。
        都是编程错误，必须响亮地失败：静默减成负数会让闸门永久变松。
        """
        if self._inflight <= 0:
            raise RuntimeError("release() 调用次数多于 try_admit() 成功次数")

        if priority is None:
            # 找出"哪几类还有在途"，而不是拿总数去减——总数减一不报错，
            # 但会让分类计数永久偏移，分类配额随之失真。
            busy = [i for i in range(len(_PRIORITY_NAMES)) if self._inflight_by_class[i] > 0]
            if len(busy) != 1:
                # 多类在途时无从判断该还哪个配额：猜错了那一类的配额会一直
                # 少一个，表现为"明明没满却总是拒绝"。
                # 注意这里不能调用 self.snapshot()：release 已经被 _synchronized
                # 包住，普通 Lock 不可重入，再进一次会死锁。
                current = {
                    name: self._inflight_by_class[idx]
                    for idx, name in enumerate(_PRIORITY_NAMES)
                }
                current["total"] = self._inflight
                raise ValueError(
                    "多类请求同时在途，release() 必须显式指定 priority="
                    f"0/1/2（当前 {current}）"
                )
            index = busy[0]
        else:
            index = self._check_priority(priority)
            if self._inflight_by_class[index] <= 0:
                raise RuntimeError(
                    f"{_PRIORITY_NAMES[index]} 类没有在途请求，release(priority={index}) 无效"
                )

        self._inflight_by_class[index] -= 1
        self._inflight -= 1

    # ══ 内部工具 ══

    @staticmethod
    def _check_priority(priority: int) -> int:
        """校验优先级并转成队列下标（0/1/2）。

        `@staticmethod` 的语法：加了这个装饰器的方法不需要 `self`，
        因为它只用参数、不碰实例状态；调用方式是 `AdmissionController._check_priority(x)`
        或 `self._check_priority(x)`，不用先造对象。

        参数
        ----
        priority : int
            外部传入的优先级；接受 int，也接受能 int() 的枚举（如 scheduler.Priority）。

        返回
        ----
        int
            0/1/2 之一，可直接作为 `_inflight_by_class` 的下标。

        失败行为
        --------
        类型不是整数、或数值超出 0/1/2 时抛 ValueError。
        """
        # 小数优先级会被 int() 静默截断（1.9 → 1），必须在入口拦住。
        if isinstance(priority, float) and not priority.is_integer():
            raise ValueError(f"非法优先级：{priority!r}（必须是整数 0/1/2）")

        try:
            index = int(priority)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"非法优先级：{priority!r}") from exc

        if index < 0 or index >= len(_PRIORITY_NAMES):
            raise ValueError(f"非法优先级：{priority!r}（只允许 0/1/2）")
        return index

    @staticmethod
    def _retry_after_ms(bucket: TokenBucket, amount: float, now: float | None) -> int:
        """把"还差多久攒够 amount 个令牌"换算成毫秒整数。

        参数
        ----
        bucket : TokenBucket
            刚刚拒绝本次请求的那个桶（请求桶或 token 桶）。
        amount : float
            被拒绝时想取走的令牌数。
        now : float | None
            当前时间，和判定时用同一个值，保证算出来的等待时间自洽。

        返回
        ----
        int
            毫秒数，至少为 1。为什么至少 1：如果给 0，客户端可能立刻重试并
            再次被拒，形成忙等；1ms 是"确实需要等"的最小可表达值。

        为什么向上取整：retry_after 是给客户端的承诺时间，向下取整会让它在
        令牌刚好还差一点点时就回来，再被拒一次。
        """
        seconds = bucket.time_until(amount, now)
        return max(1, math.ceil(seconds * 1000.0))
