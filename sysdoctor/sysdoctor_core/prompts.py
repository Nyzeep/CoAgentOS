"""提示词加载器：按 __file__ 定位 sysdoctor/prompts/*.txt。"""

import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_SYSDOCTOR = os.path.abspath(os.path.join(_HERE, ".."))
PROMPT_DIR = os.path.join(_SYSDOCTOR, "prompts")


SHARED_ANALYST_PREFIX = "_shared_analyst_prefix"


def load(name: str) -> str:
    """读取指定提示词文本；缺失时立即抛 FileNotFoundError，避免静默降级。"""
    path = os.path.join(PROMPT_DIR, f"{name}.txt")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def load_analyst(name: str) -> str:
    """拼接字节完全一致的共享 Analyst 前缀与领域特化后缀。

    该布局针对 vLLM ``--enable-prefix-caching``（参考 KVFlow, arXiv:2507.07400）：
    Wave 1 四路并行 Analyst 的 system prompt 共享同一段前缀 token，
    首条请求 prefill 后其余 3 路可直接命中前缀 KV cache，降低并发 TTFT。
    ``load(name)`` 保留原语义以兼容既有单测与独立调用。
    """
    prefix = load(SHARED_ANALYST_PREFIX)
    suffix = load(name)
    return f"{prefix}\n\n{suffix}"


def names() -> list[str]:
    if not os.path.isdir(PROMPT_DIR):
        return []
    return sorted(
        filename[:-4]
        for filename in os.listdir(PROMPT_DIR)
        if filename.endswith(".txt") and not filename.startswith("_")
    )
