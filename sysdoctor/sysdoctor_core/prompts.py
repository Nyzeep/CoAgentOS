"""提示词加载器：按 __file__ 定位 sysdoctor/prompts/*.txt。"""

import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_SYSDOCTOR = os.path.abspath(os.path.join(_HERE, ".."))
PROMPT_DIR = os.path.join(_SYSDOCTOR, "prompts")


def load(name: str) -> str:
    """读取指定提示词文本；缺失时立即抛 FileNotFoundError，避免静默降级。"""
    path = os.path.join(PROMPT_DIR, f"{name}.txt")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def names() -> list[str]:
    if not os.path.isdir(PROMPT_DIR):
        return []
    return sorted(filename[:-4] for filename in os.listdir(PROMPT_DIR) if filename.endswith(".txt"))
