from queue import Queue
from typing import List
REQUEST_QUEUE: dict[str, Queue] = {}
# REQUEST_QUEUE: dict[str, []] = {}


def getMessage(q: List, timeout: float = 0.1):
    # timeout 做成参数是为了让调度器实现“等到第一批后立即开始批窗口”；
    # 默认 0.1 保持不变，memory/storage/tool 等旧调用方不需要跟着改。
    return q.get(block=True, timeout=timeout)
    # return q.pop(0)

def addMessage(q: List, message: str):
    # q.append(message)
    q.put(message)
    return None

def isEmpty(q: List):
    # return len(q) == 0
    return q.empty()