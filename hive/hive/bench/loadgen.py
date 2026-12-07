"""M0 基线压测器：测出单个推理端点（vLLM / Ollama / 任意 OpenAI 兼容服务）的真实能力。

为什么需要它
------------
调研稿里的所有目标值（并发 16、P95 延迟、KV 命中率）都是假设。
在写调度器之前，必须先用同一把尺子量出：

    1. 单卡 8B 在多大并发下开始排队（TTFT 拐点）；
    2. 每个 token 的平均耗时（TPOT），以及它随 batch 变大如何变化；
    3. 端点实际能承受多少并发（再往上只会增加延迟，不增加吞吐）。

这个脚本只做"闭环压测"：固定并发数，持续发固定数量的请求，
统计延迟分位数和吞吐。它不做开放式压测（按到达率发请求），
因为 M0 只需要回答"这个端点最多能同时服务多少个 agent"。

指标口径
--------
    TTFT  从发出请求到收到第一个非空 content 片段的时间（毫秒）。
          非流式模式下无法拆分，记作总耗时，报告中会标注。
    TPOT  首 token 之后，平均每个输出 token 的耗时（毫秒）。
          公式：(总耗时 - TTFT) / (completion_tokens - 1)。
    Goodput
          成功且 TTFT <= SLO 的请求数。它比"吞吐"更接近用户体验：
          一个吞吐很高但全部超时的系统，goodput 是 0。

依赖
----
只用标准库（urllib / threading / json）。GPU 机器上往往不方便装新包，
少一个依赖就少一次"pip 装不上"的阻塞。
"""

from __future__ import annotations

# argparse：标准库的命令行参数解析，把 --concurrency 这类参数变成 Python 变量。
import argparse
# itertools.count：生成 0,1,2,... 的无限计数器，多个线程共用一个就能"领号"。
import itertools
# json：请求体编码、响应解析、报告落盘都靠它。
import json
# threading：只用一把锁保护结果列表和计数器。
#   为什么不用 asyncio：压测器要尽量少引入变量，线程模型和真实 agent 的
#   同步调用方式一致，测出来的数字更接近生产。
import threading
# time.perf_counter：单调时钟，不受系统时间调整影响，用来算延迟。
import time
# urllib.error / urllib.request：标准库 HTTP 客户端。
#   不用 requests：M0 要求零第三方依赖；流式读取用 urlopen 返回的对象即可。
import urllib.error
import urllib.request
# ThreadPoolExecutor：固定大小的线程池，正好对应"固定并发"的压测模型。
from concurrent.futures import ThreadPoolExecutor
# dataclass：自动生成 __init__/__repr__，让配置和结果类只写字段不写样板代码。
from dataclasses import asdict, dataclass, field
# Any：表示"这里可以是任意类型"，主要用在 JSON 解析出来的字典上。
from typing import Any

# summarize 负责分位数；拆在 stats.py 里，方便单独测试算法。
from hive.bench.stats import summarize

# ── 默认值：改之前先想清楚影响的报告口径 ──────────────────────────────

DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"
"""默认端点。vLLM 默认 8000；AIOS 内核也是 8000，但路径不同（/query）。
压测时通常直接打 vLLM 的 /v1，绕过 AIOS，先量引擎本身的上限。"""

DEFAULT_TIMEOUT_S = 120.0
"""单次 HTTP 操作超时。8B 模型在 CPU 上可能很慢，给足 120 秒；
它同时是"卡死保护"：没有超时的压测会永远挂住。"""

DEFAULT_SLO_TTFT_MS = 2000.0
"""M0 的默认 SLO：首 token 2 秒内算"可接受"。
依据是交互式 agent 的常见体感阈值，不是官方标准；报告里要写明这一行。"""


@dataclass(frozen=True)
class LoadConfig:
    """一次压测的全部参数。

    frozen=True 表示实例创建后字段不能改。
    为什么冻结：压测结果必须能追溯到"当时用的什么配置"，
    如果跑到一半有人改了并发数，报告就失去意义。

    字段说明
    --------
    base_url : str
        OpenAI 兼容根地址，必须包含 /v1，例如 http://127.0.0.1:8000/v1。
    model : str
        模型名，必须和服务端 --served-model-name 一致。
    api_key : str
        Bearer token。本地 vLLM 随便填，云端必须真 key。
    concurrency : int
        同时最多有多少个请求在途。M0 的核心自变量。
    requests : int
        总共发多少个请求。样本太少时 P99 没有意义（至少 100 个）。
    max_tokens : int
        每次请求要求生成的最大 token 数，决定单请求占用 GPU 的时间。
    prompt_chars : int
        输入提示词的字符数（不是 token 数）。用固定字符长度做近似，
        避免为了精确分词再引入 tokenizer 依赖。
    timeout_s : float
        单次 HTTP 操作超时（秒）。
    slo_ttft_ms : float
        Goodput 判定阈值（毫秒）。
    stream : bool
        是否用流式请求。只有流式才能测出真实 TTFT。
    include_usage : bool
        是否在流式请求里要求服务端在最后一块返回 usage。
        vLLM 支持；个别兼容实现不支持，遇到 400 时关掉，token 数会退化为估算。
    temperature : float
        采样温度。压测建议 0，减少输出长度波动。
    """

    base_url: str = DEFAULT_BASE_URL
    model: str = ""
    api_key: str = "EMPTY"
    concurrency: int = 4
    requests: int = 16
    max_tokens: int = 128
    prompt_chars: int = 800
    timeout_s: float = DEFAULT_TIMEOUT_S
    slo_ttft_ms: float = DEFAULT_SLO_TTFT_MS
    stream: bool = True
    include_usage: bool = True
    temperature: float = 0.0

    def validate(self) -> None:
        """检查参数是否自相矛盾，不合法直接抛 ValueError。

        为什么不在 __post_init__ 里校验：
            frozen dataclass 的 __post_init__ 也能做，但测试里想构造
            "故意非法的配置"来验证报错，显式调用更容易控制时机。
        """
        if not self.model:
            raise ValueError("必须指定模型名（--model）")
        if self.concurrency < 1:
            raise ValueError("并发数必须 >= 1")
        if self.requests < 1:
            raise ValueError("请求数必须 >= 1")
        if self.max_tokens < 1:
            raise ValueError("max_tokens 必须 >= 1")
        if self.prompt_chars < 1:
            raise ValueError("prompt_chars 必须 >= 1")
        if self.timeout_s <= 0:
            raise ValueError("超时必须 > 0")


@dataclass
class RequestResult:
    """单个请求的结果。

    字段说明
    --------
    ok : bool
        是否成功拿到完整响应。任何异常都记 False，不向外抛。
    ttft_ms : float | None
        首 token 延迟。非流式或失败时为 None（不是 0，0 会被误当成"极快"）。
    total_ms : float
        从发请求到读完响应的总耗时。
    completion_tokens : int
        输出 token 数；优先取服务端 usage，缺失时为近似值。
    prompt_tokens : int
        输入 token 数；优先取 usage，缺失时为字符数/4 的估算。
    token_source : str
        "usage" 表示服务端给了精确值；"estimated" 表示本地估算。
    error : str
        失败原因，成功时为空串。
    """

    ok: bool
    ttft_ms: float | None
    total_ms: float
    completion_tokens: int
    prompt_tokens: int
    token_source: str
    error: str = ""


@dataclass
class LoadReport:
    """一次压测的完整结果，可直接 json.dumps。

    字段说明
    --------
    config : dict
        压测参数快照，保证报告可追溯。
    wall_s : float
        从第一个请求发出到最后一个请求结束的墙钟时间（秒）。
    summary : dict
        汇总指标，键见 run_load 里的构造。
    errors : list[str]
        前 5 条错误样例。全量错误太多，报告里只留"能定位问题"的几条。
    """

    config: dict[str, Any]
    wall_s: float
    summary: dict[str, Any]
    errors: list[str] = field(default_factory=list)


# ── 请求构造 ──────────────────────────────────────────────────────────

_PROMPT_UNIT = "请阅读下面的运维记录，找出其中与磁盘空间有关的信息，并用一句话概括。"
"""提示词的最小重复单元。选运维文本是为了贴近 sysdoctor 的真实负载。"""


def build_prompt(chars: int) -> str:
    """生成一段固定长度的中文提示词，用来近似控制输入规模。

    参数
    ----
    chars : int
        目标字符数。实际长度会 >= chars（按整句重复，不截断半句）。

    返回
    ----
    str
        可直接放进 messages 的文本。

    为什么不做精确 token 控制：
        精确分词需要加载模型 tokenizer（几百 MB），而 M0 只需要
        "不同并发下输入规模一致"；字符数一致已经足够做横向对比。
    """
    if chars <= 0:
        return ""

    # 整除算出需要重复几遍，再 +1 保证长度不短于目标。
    repeat = chars // len(_PROMPT_UNIT) + 1
    text = _PROMPT_UNIT * repeat

    # 注释：切片 text[:chars] 会截断在字符边界，中文不会被切坏，
    # 因为 Python 的 str 按 Unicode 码点索引，不是按字节。
    return text[:chars]


def _http_post_json(url: str, payload: dict[str, Any], api_key: str, timeout_s: float):
    """发一个 JSON POST，返回未读取的响应对象（供流式逐行读）。

    参数
    ----
    url : str
        完整地址，例如 http://host:8000/v1/chat/completions。
    payload : dict
        请求体，会被 json.dumps 编码成 UTF-8。
    api_key : str
        放进 Authorization 头。
    timeout_s : float
        单次 socket 操作超时（连接、读一块数据）。注意它不是"整个请求"的总时限。

    返回
    ----
    http.client.HTTPResponse
        调用方负责 read/readline，并在结束后 close（用 with 自动关）。

    失败行为
    --------
    抛 urllib.error.HTTPError / URLError / TimeoutError，
    由 one_request 统一转成失败结果。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            # Authorization 用 Bearer 方案，是 OpenAI 兼容接口的事实标准。
            "Authorization": f"Bearer {api_key}",
        },
    )
    # urlopen 的 timeout 同时作用于连接和每次读；返回的对象支持 readline()。
    return urllib.request.urlopen(request, timeout=timeout_s)


def _iter_sse_objects(response):
    """把 SSE 响应逐行解析成 JSON 对象。

    参数
    ----
    response : http.client.HTTPResponse
        urlopen 返回的流式响应。

    生成
    ----
    dict
        每一条以 "data: " 开头的 JSON；"[DONE]" 不产出，直接结束循环。

    为什么用生成器（yield）而不是一次性返回列表：
        流式响应的价值就是"边收边处理"；先读完再解析会把 TTFT 测成总耗时。
        yield 每次只交出一个对象，调用方立刻能记录首 token 时间。
    """
    while True:
        # readline 读一行（以 \n 结尾）；连接关闭时返回 b""。
        raw = response.readline()
        if not raw:
            break

        # errors="replace"：宁可把异常字节替换掉，也不要因为编码问题让整次压测失败。
        line = raw.decode("utf-8", errors="replace").strip()
        if not line or not line.startswith("data:"):
            # SSE 还可能有 event:/id:/注释行，本脚本不需要，统一跳过。
            continue

        payload = line[len("data:"):].strip()
        if payload == "[DONE]":
            break

        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            # 有些服务会在流里插入非 JSON 的心跳行；跳过比让整次请求失败更合理。
            continue

        yield obj


def _extract_delta_text(obj: dict[str, Any]) -> str:
    """从一块流式响应里取出增量文本。

    参数
    ----
    obj : dict
        单个 SSE JSON 对象。

    返回
    ----
    str
        增量内容；没有内容（例如纯 usage 块）时返回空串。

    兼容性说明
    ----------
    OpenAI/vLLM 用 choices[0].delta.content；
    个别实现用 choices[0].text（补全接口风格），这里一起兼容。
    """
    choices = obj.get("choices") or []
    if not choices:
        # 流式最后一块只带 usage，choices 是空数组，属于正常情况。
        return ""

    first = choices[0] or {}
    delta = first.get("delta") or {}
    content = delta.get("content")

    if content is None:
        content = first.get("text")

    return content or ""


def one_request(cfg: LoadConfig, prompt: str, index: int) -> RequestResult:
    """发一个请求并计时。

    参数
    ----
    cfg : LoadConfig
        压测参数（只读）。
    prompt : str
        本次请求的输入文本，所有请求共用同一段，便于命中前缀缓存。
    index : int
        请求序号，只用于日志/错误定位，不参与业务。

    返回
    ----
    RequestResult
        成功或失败的结果；本函数不抛异常。

    为什么所有异常都在这里吃掉：
        压测里个别请求失败是正常现象（限流、超时），
        让它冒泡会中断整个线程池，剩下的样本就没了。
    """
    # f-string：把变量直接嵌进字符串。这里拼 /chat/completions 路径。
    url = f"{cfg.base_url.rstrip('/')}/chat/completions"

    payload: dict[str, Any] = {
        "model": cfg.model,
        "messages": [
            # system 固定不变，配合相同前缀，服务端的前缀缓存才有机会命中。
            {"role": "system", "content": "你是运维分析助手，回答尽量简短。"},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": cfg.max_tokens,
        "temperature": cfg.temperature,
        "stream": cfg.stream,
    }
    if cfg.stream and cfg.include_usage:
        # stream_options 是 OpenAI 的扩展字段：要求最后一块返回 usage，
        # 否则流式响应里没有精确 token 数，只能按块计数估算。
        payload["stream_options"] = {"include_usage": True}

    started = time.perf_counter()
    first_token_at: float | None = None
    completion_tokens = 0
    prompt_tokens = 0
    token_source = "estimated"
    chunks = 0
    text_chars = 0

    try:
        with _http_post_json(url, payload, cfg.api_key, cfg.timeout_s) as response:
            if not cfg.stream:
                # 非流式：一次读完。此时无法拆分首 token，TTFT 记作总耗时。
                body = json.loads(response.read().decode("utf-8", errors="replace"))
                ended = time.perf_counter()
                usage = body.get("usage") or {}
                text = ""
                choices = body.get("choices") or []
                if choices:
                    text = ((choices[0] or {}).get("message") or {}).get("content") or ""
                completion_tokens = int(usage.get("completion_tokens") or 0)
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                token_source = "usage" if completion_tokens else "estimated"
                if not completion_tokens:
                    # 没有 usage 时，用"字符数/2"粗估中文 token：
                    # 中文一个字大约 1–2 token，除以 2 是保守下界，报告里会标明估算。
                    completion_tokens = max(1, len(text) // 2)
                return RequestResult(
                    ok=True,
                    ttft_ms=(ended - started) * 1000.0,
                    total_ms=(ended - started) * 1000.0,
                    completion_tokens=completion_tokens,
                    prompt_tokens=prompt_tokens,
                    token_source=token_source,
                )

            # 流式：逐块读，第一块非空文本就是 TTFT 的时间点。
            for obj in _iter_sse_objects(response):
                now = time.perf_counter()
                delta_text = _extract_delta_text(obj)
                if delta_text:
                    chunks += 1
                    text_chars += len(delta_text)
                    if first_token_at is None:
                        first_token_at = now

                usage = obj.get("usage") or {}
                if usage:
                    # 以服务端最后给出的 usage 为准，它会覆盖之前的估算。
                    completion_tokens = int(usage.get("completion_tokens") or completion_tokens)
                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                    token_source = "usage"

            ended = time.perf_counter()

    except urllib.error.HTTPError as exc:
        # HTTPError 本身也是响应对象，读取 body 才能看到服务端的报错原因。
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        return RequestResult(
            ok=False,
            ttft_ms=None,
            total_ms=(time.perf_counter() - started) * 1000.0,
            completion_tokens=0,
            prompt_tokens=0,
            token_source="estimated",
            error=f"HTTP {exc.code}: {detail}",
        )
    except Exception as exc:  # noqa: BLE001 —— 压测器必须兜住一切，避免线程池被单个请求打断
        return RequestResult(
            ok=False,
            ttft_ms=None,
            total_ms=(time.perf_counter() - started) * 1000.0,
            completion_tokens=0,
            prompt_tokens=0,
            token_source="estimated",
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
        )

    if token_source != "usage":
        # 没有 usage 时用块数近似 token 数：vLLM 默认一个块一个 token，
        # 其他实现可能合并多个 token，误差在报告里如实标注。
        completion_tokens = max(1, chunks)
        # 输入 token 用"字符数/2"估算，理由同上。
        prompt_tokens = max(1, len(prompt) // 2)

    total_ms = (ended - started) * 1000.0
    ttft_ms = ((first_token_at - started) * 1000.0) if first_token_at is not None else None

    return RequestResult(
        ok=True,
        ttft_ms=ttft_ms,
        total_ms=total_ms,
        completion_tokens=completion_tokens,
        prompt_tokens=prompt_tokens,
        token_source=token_source,
    )


def _tpot_ms(result: RequestResult) -> float | None:
    """算单个请求的 TPOT；样本不足时返回 None。

    参数
    ----
    result : RequestResult
        成功的请求结果。

    返回
    ----
    float | None
        毫秒/token；首 token 缺失或输出不足 2 个 token 时返回 None。

    为什么用 (n-1) 而不是 n：
        第一个 token 的耗时已经算进 TTFT 了，再除一次会把它重复计入。
    """
    if not result.ok or result.ttft_ms is None:
        return None
    if result.completion_tokens <= 1:
        return None

    return max(0.0, (result.total_ms - result.ttft_ms) / (result.completion_tokens - 1))


def run_load(cfg: LoadConfig) -> LoadReport:
    """按固定并发跑完一批请求，返回汇总报告。

    参数
    ----
    cfg : LoadConfig
        压测参数；函数开始前会调用 validate()。

    返回
    ----
    LoadReport
        可直接序列化为 JSON 的报告对象。

    并发模型
    --------
    "闭环 + 工作线程领号"：起 concurrency 个线程，每个线程循环领取下一个请求序号，
    直到 requests 发完。这样任意时刻在途请求数不超过 concurrency，
    且不会因为创建几万个 Future 把内存打爆。
    """
    cfg.validate()

    prompt = build_prompt(cfg.prompt_chars)
    results: list[RequestResult] = []
    results_lock = threading.Lock()
    counter = itertools.count()
    # 注释：next(counter) 在 CPython 里是原子的，但"读号 + 判断越界 + 记录"不是，
    # 所以用锁包住整个领号区间，避免多个线程拿到同一个序号。

    def worker() -> None:
        """一个工作线程的主循环：领号 → 发请求 → 记结果。"""
        while True:
            with results_lock:
                index = next(counter)
                if index >= cfg.requests:
                    return
            result = one_request(cfg, prompt, index)
            with results_lock:
                results.append(result)

    started = time.perf_counter()
    # with 会在代码块结束时调用 shutdown(wait=True)，保证所有线程收尾后再统计。
    with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
        # 提交 concurrency 个 worker；每个 worker 自己循环领号。
        list(pool.map(lambda _: worker(), range(cfg.concurrency)))
    wall_s = time.perf_counter() - started

    ok_results = [r for r in results if r.ok]
    ttfts = [r.ttft_ms for r in ok_results if r.ttft_ms is not None]
    totals = [r.total_ms for r in ok_results]
    tpots = [v for v in (_tpot_ms(r) for r in ok_results) if v is not None]

    good = [
        r for r in ok_results
        if (r.ttft_ms if r.ttft_ms is not None else r.total_ms) <= cfg.slo_ttft_ms
    ]

    completion_tokens = sum(r.completion_tokens for r in ok_results)
    prompt_tokens = sum(r.prompt_tokens for r in ok_results)

    summary: dict[str, Any] = {
        "requests": cfg.requests,
        "ok": len(ok_results),
        "failed": len(results) - len(ok_results),
        # 成功率用"成功数/计划数"，而不是"成功数/实际发出数"，
        # 这样线程异常导致的漏发也会体现在数字里。
        "success_rate": len(ok_results) / cfg.requests if cfg.requests else 0.0,
        "goodput": len(good),
        "goodput_rate": len(good) / cfg.requests if cfg.requests else 0.0,
        "ttft_ms": summarize(ttfts),
        "total_ms": summarize(totals),
        "tpot_ms": summarize(tpots),
        "completion_tokens": completion_tokens,
        "prompt_tokens": prompt_tokens,
        # 吞吐按"输出 token / 墙钟秒"算；输入 token 单独列，方便算成本。
        "output_tokens_per_s": (completion_tokens / wall_s) if wall_s > 0 else 0.0,
        "requests_per_s": (len(ok_results) / wall_s) if wall_s > 0 else 0.0,
        # token 来源只要有一条是估算，就整体标 estimated，避免报告"看起来精确"。
        "token_source": (
            "usage"
            if ok_results and all(r.token_source == "usage" for r in ok_results)
            else "estimated"
        ),
        "slo_ttft_ms": cfg.slo_ttft_ms,
    }

    errors = [r.error for r in results if not r.ok][:5]

    return LoadReport(
        config=asdict(cfg),
        wall_s=wall_s,
        summary=summary,
        errors=errors,
    )


# ── 报告输出 ──────────────────────────────────────────────────────────

def report_to_markdown(report: LoadReport) -> str:
    """把报告渲染成一段 Markdown，方便直接贴进交接文档。

    参数
    ----
    report : LoadReport
        run_load 的返回值。

    返回
    ----
    str
        包含配置表和指标表的 Markdown 文本。
    """
    cfg = report.config
    s = report.summary
    ttft = s["ttft_ms"]
    total = s["total_ms"]
    tpot = s["tpot_ms"]

    lines = [
        "# M0 压测报告",
        "",
        "## 配置",
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| 端点 | `{cfg['base_url']}` |",
        f"| 模型 | `{cfg['model']}` |",
        f"| 并发 | {cfg['concurrency']} |",
        f"| 请求数 | {cfg['requests']} |",
        f"| max_tokens | {cfg['max_tokens']} |",
        f"| 输入字符数 | {cfg['prompt_chars']} |",
        f"| 流式 | {cfg['stream']} |",
        f"| SLO(TTFT) | {cfg['slo_ttft_ms']} ms |",
        "",
        "## 结果",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 墙钟时间 | {report.wall_s:.2f} s |",
        f"| 成功 / 失败 | {s['ok']} / {s['failed']} |",
        f"| 成功率 | {s['success_rate']:.1%} |",
        f"| Goodput（满足 SLO） | {s['goodput']} ({s['goodput_rate']:.1%}) |",
        f"| TTFT 均值 / P50 / P95 / P99 | {ttft['mean']:.1f} / {ttft['p50']:.1f} / {ttft['p95']:.1f} / {ttft['p99']:.1f} ms |",
        f"| 总延迟 均值 / P95 / P99 | {total['mean']:.1f} / {total['p95']:.1f} / {total['p99']:.1f} ms |",
        f"| TPOT 均值 / P95 | {tpot['mean']:.1f} / {tpot['p95']:.1f} ms |",
        f"| 输出吞吐 | {s['output_tokens_per_s']:.1f} tokens/s |",
        f"| 请求吞吐 | {s['requests_per_s']:.2f} req/s |",
        f"| 输出 token 总数 | {s['completion_tokens']} |",
        f"| token 计数来源 | {s['token_source']} |",
        "",
        "> 口径说明：TTFT 只在流式模式下可测；非流式请求的 TTFT 等于总耗时。",
        "> `token_source=estimated` 表示服务端没有返回 usage，token 数由块数/字符数估算。",
        "",
    ]

    if report.errors:
        lines += ["## 错误样例", ""]
        lines += [f"- `{err}`" for err in report.errors]
        lines.append("")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    参数
    ----
    argv : list[str] | None
        参数列表；None 表示从 sys.argv 读取（正常命令行调用）。
        测试里传一个列表，就能在不启动子进程的情况下测参数解析。

    返回
    ----
    int
        进程退出码：0 表示压测完成（即使有请求失败），2 表示参数错误。
    """
    parser = argparse.ArgumentParser(
        description="M0 基线压测：测 TTFT / TPOT / 吞吐 / Goodput",
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="OpenAI 兼容根地址，含 /v1")
    parser.add_argument("--model", required=True, help="模型名，必须与服务端一致")
    parser.add_argument("--api-key", default="EMPTY", help="Bearer token；本地服务随便填")
    parser.add_argument("--concurrency", type=int, default=4, help="并发请求数")
    parser.add_argument("--requests", type=int, default=16, help="总请求数")
    parser.add_argument("--max-tokens", type=int, default=128, help="每次生成的最大 token 数")
    parser.add_argument("--prompt-chars", type=int, default=800, help="输入提示词字符数（近似）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="单次 HTTP 超时（秒）")
    parser.add_argument("--slo-ttft-ms", type=float, default=DEFAULT_SLO_TTFT_MS, help="SLO 阈值（毫秒）")
    parser.add_argument("--no-stream", action="store_true", help="关闭流式（TTFT 将退化为总耗时）")
    parser.add_argument("--no-usage", action="store_true", help="不请求 usage（兼容不支持的后端）")
    parser.add_argument("--temperature", type=float, default=0.0, help="采样温度，压测建议 0")
    parser.add_argument("--output", help="把 JSON 报告写到这个路径")
    parser.add_argument("--markdown", help="把 Markdown 报告写到这个路径")

    args = parser.parse_args(argv)

    cfg = LoadConfig(
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        concurrency=args.concurrency,
        requests=args.requests,
        max_tokens=args.max_tokens,
        prompt_chars=args.prompt_chars,
        timeout_s=args.timeout,
        slo_ttft_ms=args.slo_ttft_ms,
        stream=not args.no_stream,
        include_usage=not args.no_usage,
        temperature=args.temperature,
    )

    try:
        cfg.validate()
    except ValueError as exc:
        # 参数错误用退出码 2，和"压测跑完但有失败请求"区分开。
        print(f"参数错误：{exc}")
        return 2

    report = run_load(cfg)
    markdown = report_to_markdown(report)

    print(markdown)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            # ensure_ascii=False：中文原样写入，方便人看；
            # indent=2：报告要进 git，格式化后 diff 更可读。
            json.dump(asdict(report), fh, ensure_ascii=False, indent=2)

    if args.markdown:
        with open(args.markdown, "w", encoding="utf-8") as fh:
            fh.write(markdown)

    return 0


if __name__ == "__main__":
    # 只有直接 `python -m hive.bench.loadgen` 时才走这里；
    # 被 import 时不会执行，测试才能安全地导入。
    raise SystemExit(main())
