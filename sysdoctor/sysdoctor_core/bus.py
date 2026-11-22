"""
消息总线 + 黑板 + trace —— 智能体之间唯一允许的通信方式。

三个东西各自解决一个问题：

消息总线 (inbox)
    每个智能体有一个收件箱（线程安全的队列）。想找谁办事就往他的收件箱里放一封信。
    需要等对方回话时用 ask()，它会阻塞到收到回复或者超时。

黑板 (board)
    子任务的产出放在这里，按任务 id 取。为什么不在消息里直接传结果？
    因为一条发现可能几百字，来回传三遍就白烧了上千 token。
    消息里只传"去哪取"，正文只写一次。

trace（jsonl 文件）
    每发生一件事追加一行 JSON。事后用它画时序图、甘特图，
    也是答辩时证明"确实是并行、确实有双向交互"的唯一证据。

为什么自己写，不用 AIOS 内核的 Post API：
    官方文档把这个接口标成"开发中"，没有可用实现。
    接口按"将来能换成内核实现"的样子设计，到时候智能体代码一行都不用改。
"""

import itertools
import json
import queue
import threading
import time
from dataclasses import dataclass, field


@dataclass
class Msg:
    """一封信。

    @dataclass 是 Python 的语法糖：只要写出字段和类型，
    它自动生成 __init__、__repr__ 和相等比较，不用手写样板代码。
    """

    sender: str       # 谁发的
    receiver: str     # 发给谁
    kind: str         # 消息类型：task / ask / revise / approve / supplement ...
                      # 回复的消息类型统一是原类型 + "_reply"
    body: dict        # 正文（小数据，比如 {"task_id": "t_disk"}）
                      # 大结果不放在这里，放黑板，body 里只传 id

    id: int = 0       # 消息编号，0 表示"还没分配"，send 时会自动补上
    reply_to: int | None = None   # 这是对哪条消息的回复（None 表示不是回复）
    ts: float = field(default_factory=time.time)
    # 时间戳。用 default_factory=time.time 而不是 =time.time()：
    # 后者的括号会在类定义时就执行，所有消息会拿到同一个时间。
    # 加上 factory 后，每次创建消息才调用一次 time.time()。


# 类的通用读法（class 是图纸、实例是造出来的对象、self 指的是谁）
# 在 base.py 开头有一段完整说明，这里不再重复。
# 只需记住：下面每个方法里的 self.bus_xxx 都是"这个总线实例自己的数据"，
# 多个 Bus 对象之间互不影响。
class Bus:
    """总线实例。整个进程只有一个，在总控入口创建后传给所有智能体。"""

    def __init__(self, trace_path: str):
        # inbox: 名字 -> 队列。每个智能体注册后才有自己的队列。
        self.inbox: dict[str, queue.Queue] = {}

        # board: 子任务 id -> 结果字典。相当于公共白板。
        self.board: dict[str, dict] = {}

        # _wait: 消息 id -> [Event, 回复]。正在等回复的调用方登记在这里。
        # 用列表而不是元组，因为回复进来后要往里写第二个元素。
        self._wait: dict[int, list] = {}

        # itertools.count(1) 是一个"取不完的计数器"：每次 next() 返回 1、2、3……
        # 为什么不用自己写 self.n += 1：count 由 C 实现，多个线程同时 next()
        # 也不会拿到重复编号（这点在多智能体场景里很关键）。
        self._ids = itertools.count(1)   # 自增编号器，next() 一次加一，线程安全
        self._lock = threading.Lock()    # 保护 trace 文件的写入，避免多线程写串行

        self._trace = open(trace_path, "a", encoding="utf-8")
        # "a" = 追加模式。多跑几次不会覆盖历史，方便对比。

    # ── 注册与关闭 ────────────────────────────────────────────────

    def register(self, name: str) -> None:
        """给一个智能体开收件箱。每个智能体启动时调用一次。

        用 Queue 而不是 list：Queue 自带锁，
        多个线程同时 put/get 不会出错，也不用自己加锁。
        """
        self.inbox[name] = queue.Queue()

    def close(self) -> None:
        """关闭 trace 文件。总控在流程结束时调用。

        不关的话文件句柄会一直开着，进程退出前最后几行可能没刷到磁盘。
        """
        self._trace.close()

    # ── trace ────────────────────────────────────────────────────

    def log(self, ev: str, **kw) -> None:
        """往 trace 里追加一条事件。

        ev : 事件名，如 msg / task_start / task_end / task_skip
        kw : 附加字段，原样写进 JSON

        只记元数据（谁、什么时候、什么事件），不记正文。
        正文太大，写进去会让 trace 文件膨胀到无法分析，
        而且答辩展示时序图时也用不到内容。
        """
        record = {"ts": time.time(), "ev": ev, **kw}
        with self._lock:
            self._trace.write(json.dumps(record, ensure_ascii=False) + "\n")
            # ensure_ascii=False：中文原样写入，不要转成 \uXXXX，否则文件没法直接看。
            self._trace.flush()
            # flush 立刻刷到磁盘：进程崩了也不会丢最后的记录，
            # 而崩溃前的记录恰恰是最有价值的。

    # ── 发消息 ────────────────────────────────────────────────────

    def send(self, m: Msg) -> int:
        """投递一封信，返回它的编号。不阻塞。

        两种情况：
        - 这是一封回复（reply_to 不为空）且有人在等 → 直接交给等待者；
        - 其他 → 放进收件人的队列，等他自己来取。
        """
        if not m.id:
            m.id = next(self._ids)

        self.log(
            "msg",
            id=m.id,
            frm=m.sender,
            to=m.receiver,
            kind=m.kind,
            reply_to=m.reply_to,
        )

        slot = self._wait.get(m.reply_to) if m.reply_to is not None else None
        if slot:
            slot[1] = m          # 把回复塞进等待槽
            slot[0].set()        # 唤醒正在 wait() 的线程
            return m.id

        # setdefault：没有这个收件箱就先建一个。
        # 直接 inbox[receiver] 的话，对方忘了 register 就会 KeyError，
        # 而这种错误在并发场景下非常难定位。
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
        """发请求并**阻塞等待**回复，是最常用的交互方式。

        sender   : 发起方
        receiver : 接收方
        kind     : 请求类型，回复会自动变成 kind + "_reply"
        body     : 请求正文
        timeout  : 最多等多少秒，超时抛 TimeoutError

        返回 : 对方的回复消息
        """
        m = Msg(sender, receiver, kind, body, id=next(self._ids))

        slot = [threading.Event(), None]
        # Event 是一个开关：wait() 会阻塞，set() 会放行。
        # 顺序很重要——必须先登记等待槽、再发送。
        # 反过来的话，如果对方回得极快，回复到达时槽还不存在，
        # 消息会掉进收件箱，而 ask 却一直在等一个永远不会来的东西。
        self._wait[m.id] = slot

        self.send(m)

        try:
            if not slot[0].wait(timeout):
                raise TimeoutError(f"{sender} -> {receiver} {kind} 超时 {timeout}s")
            return slot[1]
        finally:
            # finally 保证无论正常返回、超时还是被异常打断，都会清掉等待槽。
            # 不清的话这个字典会越积越大（内存泄漏），
            # 而且槽里的 Event 会一直挂着。
            self._wait.pop(m.id, None)

    def reply(self, req: Msg, body: dict) -> int:
        """回复一封信。req 是收到的原始请求消息。

        注意方向反过来了：从 req.receiver（我）发给 req.sender（他）。
        reply_to 填 req.id，总线的 send 靠它把消息直接交给等待者。
        """
        return self.send(
            Msg(req.receiver, req.sender, req.kind + "_reply", body, reply_to=req.id)
        )

    # ── 收消息 ────────────────────────────────────────────────────

    def recv(self, name: str, timeout: float | None = None) -> Msg:
        """从自己的收件箱取一封信。取不到就等，最多等 timeout 秒。

        超时抛 queue.Empty（不是返回 None），这样调用方能把
        "没消息"和"消息内容恰好是 None"区分开。
        """
        return self.inbox.setdefault(name, queue.Queue()).get(timeout=timeout)

    # ── 黑板 ──────────────────────────────────────────────────────

    def put_result(self, task_id: str, result: dict) -> None:
        """把一个子任务的结果写进黑板。

        先写黑板再发消息，是这个系统的固定顺序。
        顺序反过来的话，收到消息的人可能查不到结果（读到空）。
        """
        self.board[task_id] = result

    def get_result(self, task_id: str) -> dict | None:
        """按任务 id 取结果，没有就返回 None。"""
        return self.board.get(task_id)

    def stats(self) -> dict:
        """汇总当前状态，调试时打一行就能看清全局。"""
        return {
            "agents": sorted(self.inbox),
            "board": sorted(self.board),
            "waiting": len(self._wait),
        }
