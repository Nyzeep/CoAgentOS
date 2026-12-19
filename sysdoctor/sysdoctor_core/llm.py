"""
LLM 包装层 —— 把"让模型吐出一段合格 JSON"包装成一次函数调用。

为什么要自己包一层，而不是直接用 SDK 的 llm_chat？
    SDK 那条路有三个硬伤，任何一个都会在比赛现场要命：
    1. 传不了温度。SDK 的 llm_chat 没有 temperature 参数，# 只能吃默认值 1.0，
       温度 1.0 时 8B 模型的 JSON 极不稳定。
    2. 没有超时。SDK 底层 requests.post 不传 timeout，等于"永远等下去"，
       内核一卡住，智能体不报错、不返回，就挂在那里。
    3. 不解析。返回的是字符串，还得自己剥 ```json 包裹、剥思考链。

一次调用经过的 5 层（自下而上写，方便对照）：
    llm.chat_json()          ← 本文件，高层
      → _post() → HTTP POST {内核}/query
        → 内核收到请求，重新组装成 LLMQuery，塞进调度队列
          → 模型适配层调 litellm → 端侧 Qwen 小模型（默认 Qwen3.5-9B，可回退 Qwen3-8B）
      返回值原路退回，中间几层都不解析内容，只搬运。

本项目所有对模型的调用都必须经过这个文件，
这样将来换模型、换部署方式（云端 → 本地 vLLM），只改配置，不改业务代码。
"""

import json
import os
import re
import threading
from collections.abc import Callable
from functools import lru_cache

import requests
# requests：发 HTTP 请求的库，本项目用它和 AIOS 内核通信。

from cerebrum.config.config_manager import config
# config：Cerebrum SDK 的全局配置单例，能读到内核地址等设置。

from cerebrum.llm.apis import LLMQuery
# LLMQuery：SDK 定义的"一次模型请求"的报文结构，# 内核只认这个格式。


# ── 全局配置：整个进程只算一次 ────────────────────────────────────
#
# 内核地址。注意必须加兜底链，不能直接写 config.get_kernel_url()。
# 原因：这个值来自 Cerebrum/cerebrum/config/config.yaml，而该文件被
# .gitignore 忽略，新机器上可能根本没有。文件缺失时 get_kernel_url()
# 返回 None，拼出来就是 "None/query"，报一个查不到原因的错误。
#
# or 的短路特性正好当"依次尝试"用：环境变量 → 配置文件 → 默认值。
KERNEL = (
    os.environ.get("CEREBRUM_KERNEL_URL")
    or config.get_kernel_url()
    or "http://localhost:8000"
)

# 并发闸门。8 个智能体同时请求会把模型服务打爆（显存 OOM 或排队超时），
# 所以同时最多放 4 个请求进去，多的在这里排队。
# BoundedSemaphore = 有上限的信号量：release 次数超过上限会直接报错，
# 比普通 Semaphore 更容易发现"多还了一次"这类 bug。
#
# 它下面是这样用的：with _sem: 请求
# with 会把这段代码变成"进门前领一个名额、出门时自动归还"，
# 所以不用手动 acquire/release，中途抛异常也不会漏还（with 的通用说明见 dag.py）。
_sem = threading.BoundedSemaphore(int(os.getenv("SD_MAX_PARALLEL", "4")))

# 当前部署模型名。用于区分 Qwen3 与 Qwen3.5 的思考模式关闭方式：
# Qwen3.5 官方已移除 /no_think 软开关，应通过服务端 chat template 的
# enable_thinking=False 关闭（见 sysdoctor/profiles/serve_qwen35_vllm.sh）。
MODEL_NAME = os.getenv("LLM_MODEL", "")

# 是否关闭旧 Qwen3 的思考模式。设为 1 时会在系统提示词末尾加 /no_think。
# 比赛用小模型，思考链又慢又容易跑偏，通常要关。
# 默认 0 是保守设置：先确认云端接口支持这个软开关，再打开。
NO_THINK = os.getenv("SD_NO_THINK", "0") == "1"

# 是否默认启用 JSON Schema 约束解码。
# 实测发现 vLLM guided decoding 在 Tesla T4 上单次诊断约 19s，而
# “schema 字段模板进提示词 + pydantic 校验重试”只要约 3s；并行比赛场景里，
# 默认必须为速度让路。设为 SD_STRICT_JSON=1 仍可切回硬约束做对照实验。
STRICT_JSON = os.getenv("SD_STRICT_JSON", "0") == "1"


# ── 正则：提前编译好，只做一次 ────────────────────────────────────
#
# re.compile 把"正则字符串"编译成"可执行对象"。编译有开销，
# 放在函数里每次调用都要重编一遍；提到模块级就只编一次。
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)
# 匹配 Qwen3 的思考链 <think>...</think>，整段删掉。
# re.S 让 . 能匹配换行，不加的话跨行的思考链删不掉，会残留半截。
# 为什么必须删：思考链里经常出现花括号（模型在自我讨论 JSON 格式），
# 不删的话下一步抓 {"  "} 会抓到思考链里的假 JSON。

_JSON_RE = re.compile(r"\{.*\}", re.S)
# 抓一段从第一个 { 到最后一个 } 的内容。
# .* 是贪婪匹配，会一路吃到最后一个 }，正好覆盖嵌套对象，
# 不会出现"只抓到内层对象"的问题。

# 每线程复用一个 requests.Session：多智能体并发时保持到内核的 HTTP keep-alive，
# 避免每次模型请求都重新建 TCP 连接。线程局部存储也避免 Session 跨线程共享状态。
_HTTP_LOCAL = threading.local()


def _http() -> requests.Session:
    session = getattr(_HTTP_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=8)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _HTTP_LOCAL.session = session
    return session


@lru_cache(maxsize=64)
def _contract_template(model_cls) -> str:
    """缓存 JSON 模板字符串：同一 pydantic 模型的 contract 每轮都相同。"""
    return json.dumps(
        _schema_template(
            model_cls.model_json_schema(),
            omit=getattr(model_cls, "PROMPT_OMIT", frozenset()),
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _schema_template(schema: dict, defs: dict | None = None, depth: int = 0, omit: frozenset[str] = frozenset()) -> object:
    """把 JSON Schema 压缩成模型容易照抄的字段模板。

    guided decoding 很慢，所以非 strict 模式必须把契约写进提示词；
    直接塞完整 JSON Schema 又长又像说明书，小模型容易把 type/properties
    当成业务字段。这里递归生成一个“值只是占位符”的 JSON 骨架。
    """
    if depth > 8:
        return "..."
    defs = schema.get("$defs", defs or {})

    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return _schema_template(defs.get(name, {}), defs, depth + 1, omit)

    if "anyOf" in schema:
        # Optional[X] 在 schema 里是 X|null。模板选 null，避免模型为了填满模板
        # 而编造一次并不需要的追问；确实需要时提示词会明确允许它改成对象。
        if any(item.get("type") == "null" for item in schema["anyOf"]):
            return None
        return _schema_template(schema["anyOf"][0], defs, depth + 1, omit)

    if "enum" in schema:
        return schema["enum"][0]

    pattern = schema.get("pattern", "")
    # 空字符串占位会让小模型失去格式锚点；对固定编码类 pattern，
    # 给一个符合规则的最小示例，比把正则原文塞给它更容易遵循。
    if pattern.startswith("^rc"):
        return "rc1"
    if "resource|disk|network|log" in pattern:
        return "t_disk#0"

    kind = schema.get("type")
    if kind == "object":
        return {
            key: _schema_template(value, defs, depth + 1, omit)
            for key, value in (schema.get("properties") or {}).items()
            if key not in omit
        }
    if kind == "array":
        return [_schema_template(schema.get("items") or {}, defs, depth + 1, omit)]
    if kind == "integer":
        return 0
    if kind == "number":
        return 0.0
    if kind == "boolean":
        return True
    if kind == "null":
        return None
    return ""


def _strip_think(text: str) -> str:
    """删掉思考链，留下真正的回答。

    text : 模型原始输出
    返回 : 去掉 <think>...</think> 之后的文本
    """
    return _THINK_RE.sub("", text).strip()
    # re.sub(替换成什么, 原文)：把匹配到的全部换成空字符串。
    # 末尾 strip() 去掉首尾空白，避免返回以一堆换行开头的字符串。


def _extract_json(text: str) -> str:
    """从模型输出里抠出一段 JSON 文本。

    模型很少乖乖只输出 JSON，常见情况是：
        "好的，分析结果如下：\\n```json\\n{...}\\n```\\n希望有帮助！"
    这个函数负责把这些前后废话去掉，只留 {...}。

    text : 模型原始输出
    返回 : JSON 文本；找不到花括号时原样返回，交给上层报错重试
    """
    cleaned = _strip_think(text)          # 先剥思考链，再找 JSON
    match = _JSON_RE.search(cleaned)      # search = 在任意位置找，不要求从头匹配
    return match.group(0) if match else cleaned
    # 三元表达式：抓到了就返回匹配到的整段，没抓到就返回清理后的原文。
    # 不在这里抛异常，是因为"没有 JSON"应该由上层决定是重试还是放弃。


def _post(agent: str, query: LLMQuery, timeout: float) -> str:
    """发一次请求给内核，返回模型输出的文本。

    agent   : 发起请求的智能体名字，内核用它记账和做记忆隔离
    query   : 已经填好的 LLMQuery 对象
    timeout : 超时秒数。必须传！
    返回    : 模型输出的原始文本（可能带思考链，交给 _strip_think 处理）
    """
    data = {
        "query_type": "llm",              # 告诉内核这是模型请求，不是存储/记忆/工具
        "agent_name": agent,              # 谁发的
        "query_data": query.model_dump(), # pydantic 对象转普通字典；不转的话 json= 序列化会失败
    }

    with _sem:                            # 拿到一个并发名额才继续，用完自动归还
        resp = _http().post(f"{KERNEL}/query", json=data, timeout=timeout)
        # json=data 会自动把字典序列化，并设置 Content-Type: application/json。

    resp.raise_for_status()
    # HTTP 4xx/5xx 直接抛异常。不检查的话，后面 r.json() 会在 HTML 错误页上崩掉，
    # 报一个和真实原因无关的错。

    body = resp.json()["response"]
    # 注意是两层嵌套：外层是这个请求的壳，真正的响应在 "response" 里。
    # 只取一层拿到的是字典，不是文本。

    if body.get("error"):
        # 内核有时会用 HTTP 200 + error 字段表示失败，
        # 这种不会触发 raise_for_status，必须自己查一遍。
        raise RuntimeError(body["error"])

    return body["response_message"] or ""
    # or "" 兜底：模型返回空内容时这里是 None，
    # 原样传下去会让下游的 json.loads(None) 崩掉。


def chat_json(
    agent: str,
    system: str,
    user: str,
    model_cls,
    *,
    temperature: float = 0.2,
    max_tokens: int = 600,
    retries: int = 2,
    strict: bool | None = None,
    timeout: float = 120,
    check: Callable[[object], str | None] | None = None,
):
    """要求模型按指定格式输出，并校验成 model_cls 对象。

    不合格时不是直接放弃，而是把错误信息回给模型让它重写，
    最多重写 retries 次。小模型一次合格率通常只有六七成，
    这一层能把成功率拉到九成以上。

    agent       : 智能体名字
    system      : 系统提示词，定义角色和任务
    user        : 用户消息，也就是这次要处理的具体内容
    model_cls   : 期望的 pydantic 模型类，如 Findings、Diagnosis。
                  注意传的是**类本身**，不是类的实例（写法是 Findings，不是 Findings()）。
                  把类当参数传是 Python 的常规操作：函数拿到类之后，
                  既能用它校验数据（model_validate_json），
                  也能读它的名字和结构（__name__、model_json_schema）
    temperature : 采样温度。越低越稳定，规划类 0.1、分析类 0.3、报告 0.5
    max_tokens  : 最多生成多少 token。卡小一点能防跑题
    retries     : 失败后重写几次
    strict      : 是否把模型类转成 JSON Schema 交给模型做约束解码；
                  None 表示读 SD_STRICT_JSON（本地 vLLM 默认开，云端可关）
    timeout     : 单次请求超时秒数
    check       : 可选语义校验函数；返回错误字符串就按本轮失败重写。
                  JSON Schema 只能表达字段形状，表达不了“数组长度必须等于输入
                  anomalies 数量”这种跨输入约束，所以留这个窄口子。
    返回        : model_cls 的实例
    """
    if NO_THINK and "qwen3.5" not in MODEL_NAME.lower() and "qwen3_5" not in MODEL_NAME.lower():
        # 旧 Qwen3 的软开关。写在系统提示词末尾，对本次对话的每一轮都生效。
        # Qwen3.5 已不支持该软开关，改由服务端 chat template 关闭思考模式。
        system += "\n/no_think"

    strict = STRICT_JSON if strict is None else strict
    # None 的语义是"调用方没特别要求"，此时使用全局配置；
    # 显式传 True/False 则尊重单次调用，方便 A/B 测量格式错误率。

    # 非 strict 模式下，模型看不到服务端 schema；必须把字段契约写进提示词。
    # 模板比完整 JSON Schema 短得多，而且 prefix cache 会复用这段固定前缀。
    contract = _contract_template(model_cls)
    system += "\n输出必须是压缩成一行的 JSON，字段严格匹配此模板；模板中的值只是类型占位，不要照抄：" + contract

    messages = [
        {"role": "system", "content": system},  # 角色设定，每次对话只发一次
        {"role": "user", "content": user},      # 具体任务
    ]

    response_format = None
    if strict:
        # 把 pydantic 模型转成 JSON Schema，模型在生成阶段就被限制住格式，
        # 连写出非法 JSON 的机会都没有。只有本地 vLLM 支持。
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": model_cls.__name__,              # schema 的名字，随便起，仅用于标识
                "schema": model_cls.model_json_schema(), # pydantic 自动生成的格式说明
                "strict": True,                           # vLLM 按 schema 做 guided decoding
            },
        }

    last_error = ""

    for _ in range(retries + 1):
        # range(retries+1) 而不是 range(retries)：第一次尝试不算"重试"，
        # 所以总共请求 1 + retries 次。
        # 循环变量写成下划线 _ 是约定：表示"这个值我不用，只是要循环这么多次"，
        # 比写 i 更直白——看到 i 会以为下面要用它编号。

        query = LLMQuery(
            messages=messages,
            action_type="chat_with_json_output",  # 让内核按 JSON 模式处理
            message_return_type="json",           # 期望返回 JSON（SDK 侧的声明）
            response_format=response_format,      # 约束解码用，None 表示不约束
            temperature=temperature,              # 内核已修复会保留这个值
            max_new_tokens=max_tokens,            # 新生成的 token 上限，不含输入
        )

        raw = _post(agent, query, timeout)   # 拿原始文本

        try:
            parsed = model_cls.model_validate_json(_extract_json(raw))
            # model_validate_json 一次做两件事：解析 JSON 字符串 + 校验字段，
            # 任何一步不合格都抛异常，直接进 except。
            if check is not None:
                problem = check(parsed)
                if problem:
                    raise ValueError(problem)
            return parsed

        except Exception as exc:
            last_error = str(exc)[:300]
            # 截断到 300 字符：完整报错可能上千字，塞回去会挤爆上下文。

            messages += [
                # 把模型自己写的错误内容发回去，让它知道错在哪
                # （只截前 1500 字，同样是为了省上下文）
                {"role": "assistant", "content": raw[:1500]},
                # 明确指出错误并要求只出 JSON
                {"role": "user", "content": f"上面的输出不合法：{last_error}\n请只输出修正后的 JSON，不要任何解释；不要增加 schema 未定义的字段，不要编造输入中不存在的事实或证据 id。"},
            ]

    # 循环走完还没成功，说明这个模型在这个任务上确实不行，报错让上层处理。
    raise ValueError(f"{agent}: 输出连续 {retries + 1} 次不合法，最后一次错误：{last_error}")


def chat_text(
    agent: str,
    system: str,
    user: str,
    *,
    temperature: float = 0.3,
    max_tokens: int = 400,
    timeout: float = 120,
) -> str:
    """要一段自然语言文本，不要求 JSON。

    用途：Reporter 写报告开头的摘要。
    固定调用一次，不重试——文本没有"格式对不对"的硬标准，
    重试也解决不了问题，反而是浪费一次模型调用。

    agent       : 智能体名字
    system      : 系统提示词
    user        : 用户消息
    temperature : 采样温度，写摘要可以稍微高一点（0.3~0.5）
    max_tokens  : 生成上限
    timeout     : 超时秒数
    返回        : 模型输出的纯文本（已剥掉思考链）
    """
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    query = LLMQuery(
        messages=messages,
        action_type="chat",              # 普通对话模式，不做 JSON 处理
        message_return_type="text",      # 期望纯文本
        temperature=temperature,
        max_new_tokens=max_tokens,
    )

    return _strip_think(_post(agent, query, timeout))
    # 即使返回文本也要剥思考链：Qwen3 开思考模式时，
    # 摘要是混在思考内容后面的，不剥会带一堆推理过程进报告。


# ── 一个补充说明，回答"为什么不直接调 OpenAI" ──────────────────────
#
# 直接调 openai 库最简单，但赛题要求"在 AIOS 框架内实现"，
# 绕开内核等于没参赛。
# 用 SDK 的 llm_chat 只有一行，但会踩上面说的三个坑。
# 所以最终选择：自己发 HTTP，但对准内核的报文格式——
# 既保留了内核的统一调度（这是赛题要的），又完全可控。
