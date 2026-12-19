"""
LLM 调用链路体检 —— 判断"跑不通"到底卡在哪一层。

为什么要单独写这个模块，而不是在命令行里直接 curl：

    模型端点可能是同事开的临时隧道、云端 API、也可能是本机 vLLM。
    三种情况下智能体报的错几乎一样（超时、内容为空、JSON 不合法），
    但根因分别落在 DNS、密钥、模型名、内核配置、我们自己的包装层。
    不分层就只能猜，而猜错一次就是半小时。

三层，自下而上：

    1. 端点层 直接按 OpenAI 协议打 {base}/models 与 {base}/chat/completions。
              绕过本项目所有代码，先确认"地址 + 密钥 + 模型名"三个信息本身成立；
    2. 内核层 GET {kernel}/status 与 {kernel}/core/llms/list。
              确认 AIOS 起来了，并且配置里确实加载到了模型；
    3. 应用层 走 sysdoctor_core.llm 的 chat_text，也就是智能体真正走的那条路。
              确认我们的包装层与内核 /query 的报文对得上。

判读规则：

    第 1 层就失败 → 不是我们的问题，把 hint 直接转给提供地址的人；
    第 1 层通过、第 3 层失败 → 我们代码或内核配置的问题；
    三层都通过 → 链路可用，剩下的只是快慢。

这个模块只负责"探测 + 判定"，不负责打印和退出码；后者在 eval/check_llm_chain.py。
这样测试可以只 import 本模块，不触发命令行解析，也不用起内核。

注意边界：这里直接 requests 打端点，是为了把"地址坏了"从"代码坏了"里分离出来，
属于诊断行为，不违反"调模型只走 sysdoctor_core.llm"的约定——
智能体的业务调用仍然必须经过 llm.py。
"""

import time
# time：标准库计时。perf_counter 是单调时钟，不受系统改时间影响，
# 比 time.time() 适合测耗时。

import requests
# requests：本项目所有 HTTP 调用都基于它（llm.py 也用它）。
# 这里同时用到它的异常类型，用来把"连不上"和"返回了错误码"区分开。


# ── 三态：体检结果只有这三种，不要用布尔值 ─────────────────────────
#
# 为什么不用 True/False：SKIP 和 FAIL 的处理方式不同。
# 没给内核地址是"没检查"，不是"检查失败"，混成 False 会让退出码误报。
PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"


# ══════════════════════════════════════════════════════════════════
# 结果对象
# ══════════════════════════════════════════════════════════════════


class ProbeResult:
    """一条检查结果。

    stage     : 这一条在测什么，如"端点模型列表"。会直接打印给人看，所以写中文；
    status    : PASS / FAIL / SKIP 三者之一；
    detail    : 具体事实，如 "200, 3 个模型，含 qwen3.5-9b" 或异常原文；
    latency_ms: 耗时毫秒数；没发请求或请求没回来时为 None；
    hint      : 失败时怎么修。这一段是要能直接转给别人的，所以写完整的判断依据。
    """

    def __init__(
        self,
        stage: str,
        status: str,
        detail: str = "",
        latency_ms: float | None = None,
        hint: str = "",
    ):
        self.stage = stage          # 检查项名称
        self.status = status        # 三态之一
        self.detail = detail        # 事实描述
        self.latency_ms = latency_ms  # 耗时，可为 None
        self.hint = hint            # 修复建议

    @property
    def ok(self) -> bool:
        """这条是否没有失败。SKIP 也算没失败，只是没检查。

        @property 让调用方写 result.ok 而不是 result.ok()；
        它本质上是个"看起来像字段的方法"，适合这种由别的字段算出来的值。
        """
        return self.status != FAIL

    def line(self) -> str:
        """拼成一行给人看的文本，格式与 check_requirements.py 保持一致。"""
        text = f"[{self.status}] {self.stage}"
        if self.detail:
            text += f"  {self.detail}"
        if self.latency_ms is not None:
            text += f"  ({_fmt_duration(self.latency_ms)})"
        return text


def _fmt_duration(ms: float) -> str:
    """把毫秒数格式化成人看着舒服的文本。

    ms: 耗时毫秒数

    返回 : 1 秒以下用 "123ms"，否则用 "1.23s"。
           本机 vLLM 单次调用常常 30~80ms，统一按秒保留两位会全部显示成
           0.00s，看不出模型与模型之间的差别。
    """
    return f"{ms:.0f}ms" if ms < 1000 else f"{ms / 1000:.2f}s"


# ══════════════════════════════════════════════════════════════════
# 错误归类：把状态码 / 异常翻译成"下一步该做什么"
# ══════════════════════════════════════════════════════════════════


def classify_http_status(code: int) -> str:
    """把 HTTP 状态码翻译成可执行的排查建议。

    code : 响应状态码

    返回 : 一句中文建议；想不出对应建议时返回空字符串（表示"就是普通的失败"）。
    """
    if code in (401, 403):
        return "密钥无效或没有该模型的权限，找提供方确认 key 是否还在有效期"
    if code == 404:
        return "路径不对：base_url 必须以 /v1 结尾，且端点是 OpenAI 兼容协议"
    if code == 429:
        return "被限流，换时间重试或降低并发（SD_MAX_PARALLEL）"
    if code == 530:
        # 530 是 Cloudflare 自定义码，出现在 Argo / quick tunnel 后面，
        # 含义是"隧道还在，但隧道后面的源站不通"。
        return "Cloudflare 530：隧道后端不存在，quick tunnel 很可能已经关闭"
    if 500 <= code < 600:
        return "服务端错误，先确认模型服务（vLLM/SGLang）本身是否还在跑"
    if 300 <= code < 400:
        return "被重定向，通常是地址少了 https 或多了路径"
    return ""


def classify_exception(exc: Exception) -> str:
    """把请求异常翻译成排查建议。

    exc : requests 抛出的异常（本模块只捕获 RequestException 家族）

    返回 : 一句中文建议。
    """
    if isinstance(exc, requests.exceptions.Timeout):
        return "请求超时：地址可达但服务不应答，检查模型是否在加载中或显存已满"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS 握手失败：地址协议或证书有问题"
    if isinstance(exc, requests.exceptions.ConnectionError):
        # ConnectionError 同时覆盖"域名解析不了"和"能解析但连不上"。
        # 两者对我们来说处理方式一样：地址已经不可用了。
        return "连不上：域名解析失败或端口不通。临时隧道（trycloudflare）重启即换名，需重新要地址"
    return "请求失败，检查地址与网络"


# ══════════════════════════════════════════════════════════════════
# 第 1 层：端点层（不经过本项目任何代码）
# ══════════════════════════════════════════════════════════════════


def _auth_headers(api_key: str) -> dict:
    """按 OpenAI 协议拼鉴权头。

    api_key : 密钥。允许为空——本地 vLLM 通常不校验，传空头反而可能被拒。
    返回    : 请求头字典；没有密钥时返回空字典。
    """
    if not api_key:
        return {}
    return {"Authorization": f"Bearer {api_key}"}


def _normalize_base(base_url: str) -> str:
    """去掉末尾斜杠，避免拼出 //models 这种路径。

    base_url : 形如 https://host/v1 或 https://host/v1/
    返回     : 不带末尾斜杠的地址
    """
    return base_url.rstrip("/")


def probe_openai_endpoint(
    base_url: str,
    api_key: str = "",
    model: str = "",
    *,
    http=None,
    timeout: float = 10.0,
) -> list[ProbeResult]:
    """体检第 1 层：直接按 OpenAI 协议访问端点。

    base_url : 端点根地址，必须含 /v1
    api_key  : 密钥，可为空
    model    : 期望存在的模型名；为空则跳过"是否包含该模型"的判断
    http     : 注入的 HTTP 客户端，默认用 requests 模块本身。
               测试里传假对象即可离线跑，不联网（详见 tests/test_llm_probe.py）
    timeout  : 单次请求超时秒数。体检要快速给出结论，默认比业务调用的 120s 短得多

    返回 : 结果列表。端点连不上时只返回一条，因为后面的检查已无意义。
    """
    http = http or requests
    # `x or y` 的短路语义正好当"有就用传入的，没有就用默认值"，
    # 比写 if http is None: http = requests 短一行。

    base = _normalize_base(base_url)
    headers = _auth_headers(api_key)
    results: list[ProbeResult] = []

    # ── 检查 1：模型列表 ──
    started = time.perf_counter()
    try:
        resp = http.get(f"{base}/models", headers=headers, timeout=timeout)
    except requests.exceptions.RequestException as exc:
        # RequestException 是 requests 所有异常的基类，
        # 用基类捕获可以一次兜住 DNS、连接、TLS、超时等各种情况。
        latency = (time.perf_counter() - started) * 1000
        results.append(
            ProbeResult(
                "端点模型列表",
                FAIL,
                f"{type(exc).__name__}: {exc}",
                latency,
                classify_exception(exc),
            )
        )
        return results
    latency = (time.perf_counter() - started) * 1000

    if resp.status_code != 200:
        results.append(
            ProbeResult(
                "端点模型列表",
                FAIL,
                f"HTTP {resp.status_code}",
                latency,
                classify_http_status(resp.status_code),
            )
        )
        return results

    try:
        ids = [item.get("id") for item in (resp.json().get("data") or [])]
    except ValueError:
        # 200 但返回 HTML（例如被网关插了一页登录页）时 .json() 抛 ValueError。
        # 这种情况状态码是"通过"的，必须靠解析失败才能发现。
        ids = []

    if model and ids and model not in ids:
        # 不判 FAIL：有些服务（如 Ollama 代理）不实现 /models 的完整列表，
        # 只要 /chat/completions 能通就仍可用。这里给事实，不做结论。
        detail = f"200，{len(ids)} 个模型，列表里没有 {model}"
        hint = f"模型名可能写错，端点上可用：{', '.join(str(i) for i in ids[:5])}"
    else:
        detail = f"200，{len(ids)} 个模型" + (f"，含 {model}" if model and model in ids else "")
        hint = ""
    results.append(ProbeResult("端点模型列表", PASS, detail, latency, hint))

    # ── 检查 2：真实对话 ──
    # 只看 /models 是不够的：模型可能被加载但显存不足，列表能出、推理必挂。
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
        # max_tokens 只给 8：体检不测能力，只测"能不能出一段非空内容"。
        # 给大了会让一条健康检查白等十几秒。
        "temperature": 0,
        # temperature 0：同样为了确定性，健康检查不需要多样性。
    }
    started = time.perf_counter()
    try:
        resp = http.post(
            f"{base}/chat/completions",
            headers={**headers, "Content-Type": "application/json"},
            # 字典解包 {**a, "k": v} 生成新字典，不修改传入的 headers；
            # 直接 headers["Content-Type"] = ... 会改掉调用方持有的对象。
            json=body,
            timeout=timeout,
        )
    except requests.exceptions.RequestException as exc:
        latency = (time.perf_counter() - started) * 1000
        results.append(
            ProbeResult(
                "端点对话调用",
                FAIL,
                f"{type(exc).__name__}: {exc}",
                latency,
                classify_exception(exc),
            )
        )
        return results
    latency = (time.perf_counter() - started) * 1000

    if resp.status_code != 200:
        results.append(
            ProbeResult(
                "端点对话调用",
                FAIL,
                f"HTTP {resp.status_code}",
                latency,
                classify_http_status(resp.status_code),
            )
        )
        return results

    try:
        choices = resp.json().get("choices") or []
        content = (choices[0].get("message") or {}).get("content") or ""
    except (ValueError, AttributeError, IndexError):
        # 依次防三种情况：不是 JSON、不是字典、choices 为空列表。
        content = ""

    if not content.strip():
        results.append(
            ProbeResult(
                "端点对话调用",
                FAIL,
                "200 但内容为空",
                latency,
                "模型可能只输出了思考链或触发了长度上限；把 max_tokens 调大再试",
            )
        )
    else:
        results.append(
            ProbeResult("端点对话调用", PASS, f'"{content.strip()[:40]}"', latency)
        )

    return results


# ══════════════════════════════════════════════════════════════════
# 第 2 层：内核层
# ══════════════════════════════════════════════════════════════════


def probe_kernel(
    kernel_url: str,
    *,
    http=None,
    timeout: float = 10.0,
) -> list[ProbeResult]:
    """体检第 2 层：AIOS 内核是否起来、是否加载了模型。

    kernel_url : 内核根地址，如 http://127.0.0.1:8000（不要带 /query）
    http       : 注入的 HTTP 客户端，测试用
    timeout    : 单次请求超时秒数

    返回 : 结果列表；内核不可用时只返回一条。
    """
    http = http or requests
    base = _normalize_base(kernel_url)
    results: list[ProbeResult] = []

    # ── 检查 1：内核存活 ──
    started = time.perf_counter()
    try:
        resp = http.get(f"{base}/status", timeout=timeout)
    except requests.exceptions.RequestException as exc:
        latency = (time.perf_counter() - started) * 1000
        hint = classify_exception(exc)
        if isinstance(exc, requests.exceptions.ConnectionError):
            hint = "内核没起来：在 AIOS/ 目录执行 python -m runtime.launch（CWD 决定能否 import 到 aios 包）"
        results.append(
            ProbeResult("内核存活", FAIL, f"{type(exc).__name__}: {exc}", latency, hint)
        )
        return results
    latency = (time.perf_counter() - started) * 1000

    if resp.status_code != 200:
        results.append(
            ProbeResult(
                "内核存活",
                FAIL,
                f"HTTP {resp.status_code}",
                latency,
                classify_http_status(resp.status_code),
            )
        )
        return results

    try:
        state = resp.json().get("status", "")
    except ValueError:
        state = ""
    # 内核 /status 在组件未全就绪时返回 "warning"，此时 HTTP 仍是 200。
    # 我们判 PASS 但保留原样输出，方便判断"起来了但模型没加载"。
    results.append(ProbeResult("内核存活", PASS, f"status={state or 'unknown'}", latency))

    # ── 检查 2：模型是否加载 ──
    # 内核起来了不代表模型能调：配置写错时 LLMAdapter 会跳过该模型，
    # 进程照常启动，直到第一个智能体请求才报错。
    started = time.perf_counter()
    try:
        resp = http.get(f"{base}/core/llms/list", timeout=timeout)
    except requests.exceptions.RequestException as exc:
        latency = (time.perf_counter() - started) * 1000
        results.append(
            ProbeResult("内核模型已加载", FAIL, f"{type(exc).__name__}: {exc}", latency,
                        classify_exception(exc))
        )
        return results
    latency = (time.perf_counter() - started) * 1000

    try:
        payload = resp.json()
        configs = payload.get("llms") or []
    except ValueError:
        payload, configs = {}, []

    if not configs:
        results.append(
            ProbeResult(
                "内核模型已加载",
                FAIL,
                payload.get("message") or "llms 为空",
                latency,
                "内核配置没渲染或字段不全：确认 AIOS/aios/config/config.yaml 里 llms.models 有 name/backend/hostname",
            )
        )
        return results

    names = ", ".join(
        f"{item.get('name')}({item.get('backend')})"
        for item in configs
        if isinstance(item, dict)
    )
    # 列表推导式 + 条件过滤：只保留字典项，防止配置里混了空值导致 get 报错。
    results.append(ProbeResult("内核模型已加载", PASS, names, latency))
    return results


# ══════════════════════════════════════════════════════════════════
# 第 3 层：应用层（智能体真正走的那条路）
# ══════════════════════════════════════════════════════════════════


def probe_llm_layer(chat_text, *, timeout: float = 120.0) -> ProbeResult:
    """体检第 3 层：用 sysdoctor_core.llm 发一次真实请求。

    chat_text : 注入的函数，签名与 sysdoctor_core.llm.chat_text 一致。
                注入而不直接 import，一是避免本模块在 import 时就去读
                CEREBRUM_KERNEL_URL（那是进程级全局量，测试里不好改），
                二是让测试可以传一个假函数，完全不联网。
    timeout   : 单次请求超时秒数，默认与业务调用一致

    返回 : 一条结果。异常一律转成 FAIL，不向上抛——
           体检脚本的目的是"报告"，不是"炸掉"。
    """
    started = time.perf_counter()
    try:
        text = chat_text(
            "probe",
            "你是连通性测试助手，只回复 pong，不要解释。",
            "ping",
            max_tokens=16,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 —— 体检要兜住所有异常，见上方说明
        latency = (time.perf_counter() - started) * 1000
        return ProbeResult(
            "项目 LLM 层（/query）",
            FAIL,
            f"{type(exc).__name__}: {exc}",
            latency,
            "内核能连但 /query 失败：多半是 query_data 报文或内核适配层的问题，"
            "先用 curl 直接打内核的 /query 接口验证",
        )
    latency = (time.perf_counter() - started) * 1000

    text = (text or "").strip()
    if not text:
        return ProbeResult(
            "项目 LLM 层（/query）",
            FAIL,
            "返回空文本",
            latency,
            "内核转发成功但模型无输出：检查服务端 chat template/thinking 开关（Qwen3.5 用 enable_thinking=false）与 max_tokens 设置",
        )
    return ProbeResult("项目 LLM 层（/query）", PASS, f'"{text[:40]}"', latency)


# ══════════════════════════════════════════════════════════════════
# 汇总
# ══════════════════════════════════════════════════════════════════


def exit_code(results: list[ProbeResult]) -> int:
    """把结果列表折算成进程退出码，给 CI 用。

    results : 所有检查结果
    返回    : 有 FAIL 返回 1，否则 0（SKIP 不算失败）
    """
    return 0 if all(item.ok for item in results) else 1


def first_latency(results: list[ProbeResult], stage: str) -> float | None:
    """取出指定检查项的耗时，用于直连与经内核的对比。

    results : 结果列表
    stage   : 精确匹配的检查项名称
    返回    : 毫秒数；找不到或没记耗时时返回 None
    """
    for item in results:
        if item.stage == stage:
            return item.latency_ms
    return None


def compare_latency(direct_ms: float | None, kernel_ms: float | None) -> str:
    """生成"直连 vs 经内核"的一行对比结论。

    direct_ms : 直连端点对话的耗时（毫秒）
    kernel_ms : 经内核 /query 的耗时（毫秒）

    返回 : 可读文本；任一缺失时说明缺哪一半。
    """
    if direct_ms is None or kernel_ms is None:
        return "耗时对比：缺少一侧数据（需要同时给 --base-url 与 --kernel-url）"

    overhead = kernel_ms - direct_ms
    head = (
        f"耗时对比：直连 {_fmt_duration(direct_ms)} / 经内核 {_fmt_duration(kernel_ms)}，"
        f"内核开销 {overhead / 1000:+.2f}s"
    )

    # 直连不到 50ms 时比例没有参考价值：本机 vLLM 常常 30ms，
    # 内核固定那 20ms 批窗口会算出 1.6x，看着像内核很慢，其实是分母太小。
    # 这种情况只报绝对开销。
    if direct_ms < 50:
        return head + "（直连本身不足 50ms，倍数无参考意义）"

    ratio = kernel_ms / direct_ms
    # 分母可能为 0（端点秒回），上面已由 50ms 下限挡住，这里不用再防。
    return head + f"（{ratio:.2f}x）"
