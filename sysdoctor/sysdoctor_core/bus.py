"""消息总线、黑板与 JSONL trace（智能体间唯一允许的通信入口）。"""

import itertools
import json
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class Msg:
    """智能体消息信封；大载荷写入黑板，body 只传 task_id。"""

    sender: str
    receiver: str
    kind: str
    body: dict
    id: int = 0
    reply_to: int | None = None
    ts: float = field(default_factory=time.time)


class Bus:
    """线程安全的消息总线 + 黑板 + 可订阅实时事件流。"""

    def __init__(self, trace_path: str):
        self.inbox: dict[str, queue.Queue] = {}
        self.board: dict[str, dict] = {}
        self._wait: dict[int, list] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._sub_lock = threading.Lock()
        self._subscribers: list[Callable[[dict], None]] = []
        self._closed = False
        self._trace = open(trace_path, "a", encoding="utf-8")

    def register(self, name: str) -> None:
        self.inbox[name] = queue.Queue()

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._sub_lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[dict], None]) -> None:
        with self._sub_lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._trace.close()

    def log(self, ev: str, **kw) -> None:
        record = {"ts": time.time(), "ev": ev, **kw}
        with self._lock:
            if not self._closed:
                self._trace.write(json.dumps(record, ensure_ascii=False) + "\n")
                self._trace.flush()
        with self._sub_lock:
            subs = list(self._subscribers)
        for fn in subs:
            try:
                fn(record)
            except Exception:
                # 订阅者故障不能影响总线主流程与 trace 完整性
                pass

    def send(self, m: Msg) -> int:
        if not m.id:
            m.id = next(self._ids)
        self.log("msg", id=m.id, frm=m.sender, to=m.receiver, kind=m.kind, reply_to=m.reply_to)
        slot = self._wait.get(m.reply_to) if m.reply_to is not None else None
        if slot:
            slot[1] = m
            slot[0].set()
            return m.id
        self.inbox.setdefault(m.receiver, queue.Queue()).put(m)
        return m.id

    def ask(
        self,
        sender: str,
        receiver: str,
        kind: str,
        body: dict,
        timeout: float = 120.0,
    ) -> Msg:
        m = Msg(sender, receiver, kind, body, id=next(self._ids))
        slot = [threading.Event(), None]
        # 必须先登记等待槽再投递，避免极快回复落在收件箱导致永久超时
        self._wait[m.id] = slot
        self.send(m)
        try:
            if not slot[0].wait(timeout):
                raise TimeoutError(f"{sender} -> {receiver} {kind} 超时 {timeout}s")
            return slot[1]
        finally:
            self._wait.pop(m.id, None)

    def reply(self, req: Msg, body: dict) -> int:
        return self.send(Msg(req.receiver, req.sender, req.kind + "_reply", body, reply_to=req.id))

    def recv(self, name: str, timeout: float | None = None) -> Msg:
        return self.inbox.setdefault(name, queue.Queue()).get(timeout=timeout)

    def put_result(self, task_id: str, result: dict) -> None:
        # 固定顺序：先 put_result 写黑板，再 send/reply 通知下游
        self.board[task_id] = result

    def get_result(self, task_id: str) -> dict | None:
        return self.board.get(task_id)

    def stats(self) -> dict:
        return {
            "agents": sorted(self.inbox),
            "board": sorted(self.board),
            "waiting": len(self._wait),
        }
