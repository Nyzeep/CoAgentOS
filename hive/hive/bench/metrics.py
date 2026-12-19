"""从 vLLM 的 Prometheus `/metrics` 抓取并汇总运行期指标。

为什么需要它
------------
压测器（loadgen）只统计"客户端看到的"数字：TTFT、TPOT、吞吐。
但判断端点瓶颈时还需要"服务端自己怎么说"，例如：

    num_requests_running   当前在飞请求数（并发是否真的打上去了）
    num_requests_waiting   排队请求数（是否开始积压）
    gpu_cache_usage_perc   KV 显存水位（离 OOM 还有多远）
    prefix_cache_hits     前缀缓存命中（sysdoctor 的固定 system 提示能否复用）

这些值由 vLLM 以 Prometheus 文本格式暴露在 `http://<host>:<port>/metrics`。
本模块负责三件事：

    1. 把 Prometheus 文本解析成 {指标名: 数值}；
    2. 在测量窗口内周期采样（后台线程），窗口外的采样会污染结论；
    3. 把一串样本折成报告能直接展示的 max / delta / 命中率。

依赖
----
只用标准库（urllib / threading）。vLLM 机器通常不方便装第三方包，
而抓 `/metrics` 只是发一个 HTTP GET，标准库足够。

口径提醒
--------
counter（以 `_total` / `_count` / `_sum` 结尾）是只增不减的累计量，
单看某一时刻的绝对值没有意义，必须用"窗口末 - 窗口初"才是这段时间的增量。
gauge（当前值）则直接看峰值，反映窗口内最紧张的时刻。
"""

from __future__ import annotations

# threading：采样要跑在后台线程，不能阻塞压测主流程。
import threading
# urllib.error / urllib.request：标准库 HTTP 客户端，GET /metrics 足够。
import urllib.error
import urllib.request
# Callable：类型注解，表示"可以被调用（带括号执行）的对象"，
# 用来描述 make_url_fetcher 的返回值和 MetricsSampler 注入的 fetch。
from typing import Callable

# ── 指标归类规则：改之前先想清楚报告里的列怎么解释 ──────────────────────

_GAUGE_KEYWORDS: tuple[str, ...] = (
    "num_requests_running",
    "num_requests_waiting",
    "gpu_cache_usage_perc",
    "cpu_cache_usage_perc",
)
"""名字里包含这些片段的指标按 gauge 处理，取窗口内的最大值。

为什么用"包含"而不是全等：vLLM 的指标名带 `vllm:` 前缀，
不同版本还可能加 `_created` 之类后缀，全等匹配一升级就失效。
这里是唯一一处允许"模糊匹配"的地方，因为它只影响展示，不影响判断逻辑。
"""

_COUNTER_SUFFIXES: tuple[str, ...] = ("_total", "_count", "_sum")
"""Prometheus 的累计量约定后缀。以它们结尾的指标用末值减首值。"""


# ── Prometheus 文本解析 ─────────────────────────────────────────────────


def parse_prometheus(text: str) -> dict[str, float]:
    """把一段 Prometheus 文本解析成 {指标名: 数值}。

    参数
    ----
    text : str
        `/metrics` 接口返回的正文，可能包含注释、空行、带标签的指标。

    返回
    ----
    dict[str, float]
        键是**去掉标签后的指标名**；同名指标（标签不同，例如不同 model_name）
        的值相加。单模型场景下这等价于取该指标总和。

    失败行为
    --------
    不抛异常。任何无法解析的行（少字段、值不是数字）直接跳过。
    理由：`/metrics` 里可能混入新版本新增的格式，压测不应因此整体失败。

    示例
    ----
    输入：
        # HELP vllm:num_requests_running 当前在飞请求数
        # TYPE vllm:num_requests_running gauge
        vllm:num_requests_running{model_name="qwen"} 3.0
        vllm:num_requests_running{model_name="llama"} 2.0
    输出：{"vllm:num_requests_running": 5.0}
    """
    metrics: dict[str, float] = {}

    # splitlines() 按行切，不保留行尾的 \n；对空字符串返回 []，后面循环自然跳过。
    for raw_line in text.splitlines():
        # 这一步同时处理空行（strip 后为空）和注释行（# HELP / # TYPE）。
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # 关键点：用 rsplit(None, 1) 从**右侧**只切一刀。
        # Prometheus 的一行是 `指标名{标签} 值 [时间戳]`，标签值里可能带空格
        # （model_name="my model"），若直接用 split() 会把标签值切碎。
        parts = line.rsplit(None, 1)
        if len(parts) != 2:
            continue

        name_part, value_part = parts

        # 去掉 {label="..."}，只保留冒号/下划线组成的指标名。
        # split("{", 1)[0] 是"在第一个 { 处切开，取左边"，没有 { 时原样返回。
        name = name_part.split("{", 1)[0].strip()
        if not name:
            continue

        try:
            value = float(value_part)
        except ValueError:
            # 值不是数字（例如版本升级后出现的新字段）时跳过，不中断整个解析。
            continue

        # 同名指标累加。get(name, 0.0) 表示"没有就按 0 起算"。
        metrics[name] = metrics.get(name, 0.0) + value

    return metrics


def scrape_metrics(url: str, timeout_s: float = 2.0) -> dict[str, float]:
    """向一个 `/metrics` 地址发 GET，返回解析后的指标字典。

    参数
    ----
    url : str
        完整地址，例如 `http://127.0.0.1:8000/metrics`。
    timeout_s : float
        连接和读取的超时（秒）。默认 2 秒：
        采样是旁路行为，不能因为 metrics 卡住而拖慢压测主流程。

    返回
    ----
    dict[str, float]
        `parse_prometheus` 的结果；服务返回空正文时是空字典。

    失败行为
    --------
    网络错误和 HTTP 错误**向上抛**（`urllib.error.URLError` /
    `urllib.error.HTTPError` / `TimeoutError`）。
    为什么不在这一层吞掉：采样器需要知道"这一帧没采到"，
    由它决定重试还是记录错误；在这里静默返回空字典会伪装成"指标为 0"。
    """
    # with 会在块结束时自动关闭响应对象（即使 read 抛异常），
    # 避免采样线程反复泄漏 socket。with 的语法首次讲解见 loadgen.py。
    with urllib.request.urlopen(url, timeout=timeout_s) as response:
        # errors="replace"：编码异常时替换坏字节，不让一个坏字符毁掉整帧指标。
        body = response.read().decode("utf-8", errors="replace")

    return parse_prometheus(body)


def make_url_fetcher(
    url: str,
    timeout_s: float = 2.0,
) -> Callable[[], dict[str, float]]:
    """返回一个"无参、调用即抓一次"的函数，供 MetricsSampler 注入。

    参数
    ----
    url : str
        要抓取的 `/metrics` 地址。
    timeout_s : float
        透传给 `scrape_metrics` 的超时。

    返回
    ----
    Callable[[], dict[str, float]]
        一个闭包：没有参数，返回指标字典。

    为什么用闭包而不是让采样器自己拼 URL：
        采样器只关心"调用 fetch 能不能拿到一帧指标"，不关心指标从哪来。
        这样测试可以传假 fetch（不联网），生产再传真实 URL。
        闭包（closure）= 内层函数记住了外层函数的 url / timeout_s，
        即使外层函数已经返回，这两个变量仍然活着。
    """

    def fetch() -> dict[str, float]:
        # url / timeout_s 来自外层函数作用域，这就是闭包"记住变量"的体现。
        return scrape_metrics(url, timeout_s)

    return fetch


# ── 样本汇总 ────────────────────────────────────────────────────────────


def summarize_samples(samples: list[dict[str, float]]) -> dict:
    """把按时间排好序的样本列表折成报告需要的三块内容。

    参数
    ----
    samples : list[dict[str, float]]
        每个元素是一帧 `parse_prometheus` 的结果，顺序必须是采样先后。
        顺序错了 counter 的 delta 会算出负数。

    返回
    ----
    dict
        固定四个键：
        samples            : int，样本帧数；
        gauges_max         : dict，gauge 指标在窗口内的最大值；
        counters_delta     : dict，counter 指标末值减首值（保留原值，
                             负数代表计数器被重置，属于异常但不吞掉）；
        prefix_cache_hit_rate : float | None，前缀缓存命中率。

    失败行为
    --------
    不抛异常。空样本时返回全空结构，调用方用 `samples == 0` 判断。
    """
    if not samples:
        return {
            "samples": 0,
            "gauges_max": {},
            "counters_delta": {},
            "prefix_cache_hit_rate": None,
        }

    gauges_max: dict[str, float] = {}
    first_seen: dict[str, float] = {}
    last_seen: dict[str, float] = {}

    for sample in samples:
        for name, value in sample.items():
            # ── gauge：窗口内取最大 ──
            # any(...) 配生成器表达式：只要名字命中任意一个关键词就为 True。
            if any(keyword in name for keyword in _GAUGE_KEYWORDS):
                # 第一次见到该指标时先登记，之后只在新值更大时覆盖。
                if name not in gauges_max or value > gauges_max[name]:
                    gauges_max[name] = value

            # ── counter：保留首末两个值 ──
            if name.endswith(_COUNTER_SUFFIXES):
                # setdefault 只在键不存在时写入，正好用来"记住第一次见到的值"。
                first_seen.setdefault(name, value)
                last_seen[name] = value

    # 字典推导式：{新键: 表达式 for 变量 in 可迭代对象}。
    # 这里遍历 last_seen 的键，逐个算出末值减首值。
    counters_delta = {
        name: last_seen[name] - first_seen[name] for name in last_seen
    }

    # 前缀缓存命中率 = 命中次数增量 / 查询次数增量。
    # 指标名是 vLLM 的固定命名；缺失或分母为 0 时给 None，
    # 因为"没有请求查缓存"和"命中率 0%"是两件事，不能混为一谈。
    hits = counters_delta.get("vllm:prefix_cache_hits_total")
    queries = counters_delta.get("vllm:prefix_cache_queries_total")
    hit_rate: float | None = None
    if hits is not None and queries:
        hit_rate = hits / queries

    return {
        "samples": len(samples),
        "gauges_max": gauges_max,
        "counters_delta": counters_delta,
        "prefix_cache_hit_rate": hit_rate,
    }


# ── 后台采样器 ──────────────────────────────────────────────────────────


class MetricsSampler:
    """在测量窗口内用后台线程周期抓取 `/metrics`。

    谁产出：压测器在"开始发请求"前后各调一次 start()/stop()。
    谁消费：压测报告读取 summary() 把服务端指标一并写进 JSON。

    为什么用后台线程而不是压测主循环里顺手抓：
        主循环被请求占满时抓不了；而且抓取要固定间隔，
        否则不同并发下采样频率不同，counter delta 不可比。

    字段说明
    --------
    _fetch        : Callable，无参，返回一帧指标；测试可注入假实现。
    _interval_s   : float，两次采样间隔（秒），默认 0.5。
                    太密会给服务端加负担，太疏会漏掉瞬时峰值。
    _samples      : list，已采到的样本，按时间顺序。
    _errors       : list[str]，最近 5 条错误，用于报告里定位"为什么没数据"。
    _lock         : 保护 _samples / _errors，因为后台线程和主线程都会碰。
    _stop_event   : threading.Event，置位表示"请退出循环"。
    _thread       : 后台线程句柄。
    """

    def __init__(
        self,
        fetch: Callable[[], dict[str, float]],
        interval_s: float = 0.5,
    ) -> None:
        """记录依赖并初始化空容器，此时**还没有开始采样**。

        参数
        ----
        fetch : Callable[[], dict[str, float]]
            无参采样函数；每次调用返回一帧指标。抛异常会被记录，不会中断线程。
        interval_s : float
            采样间隔（秒），必须 > 0；否则线程会空转占满 CPU。
        """
        if interval_s <= 0:
            raise ValueError(f"采样间隔必须 > 0，收到 {interval_s}")

        # self 是"这个对象自己"；把参数存成实例属性，start()/stop() 才能共用。
        self._fetch = fetch
        self._interval_s = interval_s
        self._samples: list[dict[str, float]] = []
        self._errors: list[str] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """启动后台采样线程；重复调用不会起第二个线程。"""
        if self._thread is not None and self._thread.is_alive():
            return

        # clear() 清掉上一轮的停止标志，保证 stop 之后还能再次 start。
        self._stop_event.clear()
        # daemon=True：主程序退出时这个线程不会把进程吊住。
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """线程主循环：抓一帧 → 记录 → 等到下一个间隔，直到 stop。

        失败行为：单次 fetch 抛出的任何异常都写进 _errors，循环继续。
        压测不能因为中途一次 502 就丢掉后面所有样本。
        """
        while not self._stop_event.is_set():
            try:
                sample = self._fetch()
            except Exception as exc:  # noqa: BLE001 —— 采样是旁路，必须兜住一切
                self._record_error(f"{type(exc).__name__}: {exc}")
            else:
                # else 属于 try 语法：没有异常时才执行。
                with self._lock:
                    self._samples.append(sample)

            # Event.wait(interval) 比 time.sleep 更好：
            # stop() 置位后线程会立刻醒来退出，不用等满一个间隔。
            self._stop_event.wait(self._interval_s)

    def stop(self) -> None:
        """置停止标志并等待线程退出。"""
        self._stop_event.set()

        if self._thread is not None:
            # join 的超时比一个采样间隔多 1 秒：正常情况下最后一次
            # fetch 最多卡 timeout_s（默认 2 秒），留出一点余量。
            self._thread.join(timeout=self._interval_s + 1)
            if self._thread.is_alive():
                # 线程没在预期时间内退出，说明 fetch 卡死了；
                # 记一条错误让报告能解释"为什么样本数偏少"。
                self._record_error("采样线程在超时时间内未退出")

    def _record_error(self, message: str) -> None:
        """追加一条错误，只保留最近 5 条。

        参数
        ----
        message : str
            错误描述，通常由"异常类型: 异常信息"拼成。

        为什么只留 5 条：全量错误会让报告膨胀，而定位问题只需要前几条样例；
        这和 loadgen 的 errors 只留 5 条是同一套取舍。
        """
        with self._lock:
            self._errors.append(message)
            # 切片 [-5:] 取最后 5 个；超过就丢掉最旧的。
            if len(self._errors) > 5:
                self._errors = self._errors[-5:]

    def summary(self) -> dict:
        """返回采样汇总，**应在 stop() 之后调用**。

        返回
        ----
        dict
            `summarize_samples` 的四个键，外加 `errors`（最近错误列表）。

        为什么要求 stop 后调用：采样线程还在跑时拿到的快照可能少最后一帧，
        报告里就会出现"样本数比预期少"的难以解释的差异。
        """
        with self._lock:
            # 复制一份再离开锁，避免汇总过程中后台线程继续 append 造成数据竞争。
            samples = list(self._samples)
            errors = list(self._errors)

        result = summarize_samples(samples)
        result["errors"] = errors
        return result
