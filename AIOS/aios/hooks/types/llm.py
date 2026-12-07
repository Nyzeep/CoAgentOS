from pydantic import BaseModel
from typing import Any, TypeAlias, Callable, List, Dict
from queue import Queue

LLMRequestQueue: TypeAlias = Queue
# LLMRequestQueue: TypeAlias = []

# 可调超时时间的阻塞取件；用 ... 是因为旧实现仍可能只接受无参调用。
LLMRequestQueueGetMessage: TypeAlias = Callable[..., object]
LLMRequestQueueAddMessage: TypeAlias = Callable[[str], None]
LLMRequestQueueCheckEmpty: TypeAlias = Callable[[], bool]


class LLMParams(BaseModel):
    llm_configs: List[Dict[str, Any]]
    log_mode: str = ("console",)
    use_context_manager: bool = False
