"""多级队列 + 动态批处理：替代 AIOS 的固定 1 秒批窗口。

问题背景
--------
`AIOS/aios/scheduler/fifo_scheduler.py` 的做法是：

    每秒醒来一次 → 把队列里所有请求一次取走 → 整批执行 → 等整批返回

这带来三个后果：
    1. 轻载时每个请求白等最多 1 秒；
    2. 重载时批无上限，一个慢请求拖住整批；
    3. 交互请求和后台批处理排同一个队，没有优先级。

本模块的做法：
    - 分三个优先级队列（交互 / 普通 / 后台）；
    - 用"最小等待 + 最大等待 + 批次上限"三个旋钮控制发车时机；
    - 每批给低优先级留出份额，避免饿死。

一个重要的设计取舍
------------------
调度器不负责"等"：`next_batch()` 是纯函数式的"现在能发什么就返回什么"，
没到时间就返回空列表。什么时候再调用它，由外层的循环决定
（可以是 1ms 轮询，也可以是事件驱动）。这样调度逻辑可以完全脱离时间测试：
测试里传入一个假的 now，就能精确验证"第 50 毫秒发生了什么"。
"""

from __future__ import annotations

# deque：双端队列。调度器只在两端操作（右边入队、左边出队），
# 比 list 的 pop(0) 快（list 头部删除是 O(n)）。
from collections import deque
from dataclasses import dataclass, field
# IntEnum：枚举成员本质是整数，可以直接比较大小。
#   为什么不用字符串：优先级要排序，字符串 "0" < "1" 的比较容易写错。
from enum import IntEnum
# perf_counter：单调时钟，用来算"等了多久"；和系统时间无关，不会被 NTP 调整影响。
import time
from typing import Any


class Priority(IntEnum):
    """请求优先级。数值越小越优先（和 UNIX nice 值相反，和多数调度器一致）。

    INTERACTIVE：用户在等结果（Planner 的第一步、对话回复）。
    NORMAL     ：agent 的常规子任务（分析、审查）。
    BATCH      ：后台任务（巡检、离线评测、记忆整理）。
    """

    INTERACTIVE = 0
    NORMAL = 1
    BATCH = 2


@dataclass
class ModelRequest:
    """一次待调度的模型请求。

    字段说明
    --------
    request_id : str
        全局唯一 ID，用于 trace、重试去重、取消传播。
    priority : Priority
        调度优先级。
    est_tokens : int
        预估的输入 + 输出 token 总量，用于 batch 预算。
        不需要精确：它的作用是防止一个超长请求把整批撑爆。
    prefix_hash : str
        稳定前缀的哈希（system prompt + 工具说明）。路由层用它找 KV 命中的副本；
        调度层暂时不用，但放在这里避免以后再加一层包装。
    enqueue_at : float
        入队时间（perf_counter 秒）。动态窗口用它算"等了多久"。
    deadline_at : float | None
        绝对截止时间（perf_counter 秒）。None 表示没有 deadline。
        当前语义：now >= deadline_at 视为"已过期"，跳过聚合窗口立即发车
        （只跳过等待，不改变优先级顺序）。真正的 EDF 全局排序留到 M1 后半段。
    payload : dict
        请求正文（messages 等）。调度器不解析它，原样传给执行层。
    """

    request_id: str
    priority: Priority = Priority.NORMAL
    est_tokens: int = 256
    prefix_hash: str = ""
    enqueue_at: float = field(default_factory=time.perf_counter)
    deadline_at: float | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BatchConfig:
    """批处理窗口的参数。每个数字都会直接影响延迟和吞吐，改之前先看注释。

    字段说明
    --------
    min_wait_ms : float
        同优先级请求的"聚合窗口"：队头还没等够这么久，就先不发，
        让同一波次的请求有机会凑成一批。
        取值依据：agent 的波次调用通常在几毫秒内一起到达，5ms 足够聚合，
        又不会让用户感知到（人眼对 10ms 以内的差异不敏感）。
    max_wait_ms : float
        任何请求最多等这么久，超过就立即发车。
        取值依据：P95 交互延迟目标通常 <2s，调度不能占掉 50ms 以上；
        这也是 `docs/M0-Baseline.md` 给出的初始上限。
    max_batch_size : int
        一批最多几个请求。和引擎的 --max-num-seqs 对齐；
        设太大只会让调度器和引擎的队列互相打架。
        当前值 16 与 2026-12-07 M0 扫描所用 vLLM 参数一致。
    max_batch_tokens : int
        一批的 token 总预算。和引擎的 --max-num-batched-tokens 对齐；
        超过这个值，引擎内部还是会切块，调度器提前切更可控。
        当前值 8192 与 2026-12-07 M0 扫描所用 vLLM 参数一致。
    interactive_share : float
        单批中交互请求最多占的比例。防止交互流量突发时把普通/后台请求饿死。
        0.5 表示一半槽位留给低优先级。
    """

    min_wait_ms: float = 5.0
    max_wait_ms: float = 50.0
    max_batch_size: int = 16
    max_batch_tokens: int = 8192
    interactive_share: float = 0.5

    def validate(self) -> None:
        """参数自检；不合法直接抛 ValueError。"""
        if self.min_wait_ms < 0:
            raise ValueError("min_wait_ms 不能为负")
        if self.max_wait_ms < self.min_wait_ms:
            raise ValueError("max_wait_ms 不能小于 min_wait_ms")
        if self.max_batch_size < 1:
            raise ValueError("max_batch_size 必须 >= 1")
        if self.max_batch_tokens < 1:
            raise ValueError("max_batch_tokens 必须 >= 1")
        if not 0 < self.interactive_share <= 1:
            raise ValueError("interactive_share 必须在 (0, 1] 之间")

    def validate_against_inflight(self, max_inflight: int) -> None:
        """和准入层的 max_inflight 做一致性检查，网关启动时调一次。

        为什么需要这个检查
        ------------------
        两个模块各自都有上限，但它们的值来自不同地方：
        调度器的 max_batch_size 对齐引擎的 --max-num-seqs，
        准入的 max_inflight 是"允许同时在途多少个请求"。
        如果一批要发 16 个、准入只放 8 个在途，那么每一批都会有一半请求
        在准入层被拒 —— 表现为"排队明明很短却大量 429"，而且两边日志都正常。
        在启动时断言一次，把这种配置错误挡在压测之前。

        参数
        ----
        max_inflight : int
            准入层的总在途上限（AdmissionConfig.max_inflight）。

        返回
        ----
        None
            通过时无返回值。返回 None 而不是 bool，是为了让"配置错"必须
            显式处理（抛异常），而不是被 `if not check(...)` 忘掉。

        失败行为
        --------
        max_inflight < 1 或 max_batch_size > max_inflight 时抛 ValueError。
        max_inflight < 1 意味着闸门关死，任何请求都进不来，没有可用场景。
        """
        if max_inflight < 1:
            raise ValueError("max_inflight 必须 >= 1（否则准入永远不放行）")
        if self.max_batch_size > max_inflight:
            # 多出来的那些请求会在准入层被拒，调度器却以为它们已经发车了。
            raise ValueError(
                f"max_batch_size({self.max_batch_size}) 不能大于 "
                f"max_inflight({max_inflight})，否则每批都会有请求被准入层丢弃"
            )


class AdaptiveBatcher:
    """三优先级队列 + 动态批处理。

    典型用法（外层调度循环）：

        batcher = AdaptiveBatcher(BatchConfig())
        batcher.submit(req)
        while True:
            batch = batcher.next_batch()
            if batch:
                execute(batch)
            else:
                sleep(0.001)      # 没到发车时间，下一毫秒再看

    为什么不用条件变量唤醒：
        批处理窗口只有几毫秒，轮询 1ms 的 CPU 开销可以忽略；
        条件变量要处理"等待期间又有新请求"的竞态，代码复杂度不划算。
        等 M1 接真实引擎、确认 CPU 占用后再优化。
    """

    def __init__(self, config: BatchConfig | None = None) -> None:
        """构造调度器。

        参数
        ----
        config : BatchConfig | None
            批处理参数；None 用默认值。
        """
        self.config = config or BatchConfig()
        self.config.validate()

        # 三个独立的 deque，下标就是 Priority 的整数值。
        # 用列表而不是字典：优先级是 0/1/2 的稠密整数，列表索引更快也更直观。
        self._queues: list[deque[ModelRequest]] = [deque(), deque(), deque()]
        self._submitted = 0

    def submit(self, request: ModelRequest) -> None:
        """把一个请求放进对应优先级队列。

        参数
        ----
        request : ModelRequest
            待调度请求；函数会读取它的 priority 和 enqueue_at。

        失败行为
        --------
        priority 不是合法枚举值时抛 ValueError —— 这类错误必须在入队时暴露，
        否则请求会永远留在某个队列里，表现为"任务卡住"。
        """
        try:
            index = int(request.priority)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"非法优先级：{request.priority}") from exc

        if index < 0 or index >= len(self._queues):
            raise ValueError(f"优先级超出范围：{index}")

        self._queues[index].append(request)
        self._submitted += 1

    def requeue(self, request: ModelRequest) -> None:
        """把已经出队、但没能放行的请求放回**队首**。

        参数
        ----
        request : ModelRequest
            之前由 `next_batch()` 返回、但准入没通过的请求。

        为什么放队首而不是队尾：
            网关的队列版会先取一批、再逐个 try_admit；如果某个请求因为
            在飞满被拒，它已经在队首等了最久。放回队尾会把它排到新请求
            后面，等价于插队，deadline 更容易被拖爆。

        失败行为
        --------
        priority 不是 0/1/2 时抛 ValueError。不增加 `_submitted`：
        这个请求已经计过数了，再加一次会让统计虚高。
        """
        try:
            index = int(request.priority)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"非法优先级：{request.priority}") from exc

        if index < 0 or index >= len(self._queues):
            raise ValueError(f"优先级超出范围：{index}")

        # appendleft 是 deque 的 O(1) 头部插入，正好对应"放回队首"。
        self._queues[index].appendleft(request)

    def pending_count(self) -> int:
        """返回当前排队的请求总数。

        返回
        ----
        int
            三个队列长度之和。已发车的请求不算在内。
        """
        return sum(len(q) for q in self._queues)

    def next_batch(self, now: float | None = None) -> list[ModelRequest]:
        """取出当前可以发车的一批请求；没有就返回空列表。

        参数
        ----
        now : float | None
            当前时间（perf_counter 秒）。None 表示取真实时间。
            测试里传入固定值，就能精确控制"等待了多久"，不用真的 sleep。

        返回
        ----
        list[ModelRequest]
            按优先级从高到低排列；同一优先级内保持 FIFO。

        规则（顺序很重要，改动前先读一遍）
        ----------------------------------
        1. 交互请求不等聚合窗口，到了就发；
        2. 普通/后台请求要等 min_wait_ms，但最多等 max_wait_ms；
        3. 一批不超过 max_batch_size 个、max_batch_tokens 个 token；
        4. 交互请求最多占 interactive_share，剩下的槽位给低优先级；
        5. 队头 deadline 已过（now >= deadline_at）时跳过聚合窗口立即发车，
           批次为空且该请求超 token 预算时也允许它单独发车。

        deadline 的边界（为什么只在本队列内生效）
        ----------------------------------------
        过期请求只是"不用再等聚合"，不是"插队"：外层循环仍按 交互 → 普通 → 后台
        的顺序访问队列，所以过期的后台请求绝不会跑到未过期的交互请求前面。
        如果做成"全局按 deadline 排序"，交互请求会被一堆早已过期的后台任务
        挤到后面去，用户侧延迟直接崩掉——deadline 是止损，不是重新定优先级。
        """
        if now is None:
            now = time.perf_counter()

        batch: list[ModelRequest] = []
        tokens = 0
        interactive_count = 0
        # 交互配额至少 1，否则 max_batch_size=1 时会把交互请求彻底挡掉。
        interactive_limit = max(1, int(self.config.max_batch_size * self.config.interactive_share))

        for priority_index in (Priority.INTERACTIVE, Priority.NORMAL, Priority.BATCH):
            queue = self._queues[int(priority_index)]

            while queue:
                head = queue[0]
                waited_ms = (now - head.enqueue_at) * 1000.0

                # 规则 5（前半）：deadline 已过 = 再攒下去只会更晚交付。
                # 判定用 `>=` 而不是 `>`：deadline_at 就是承诺的最后一刻，
                # 到了这一刻还没发就已经算违约，没有"恰好赶上"的余地。
                expired = head.deadline_at is not None and now >= head.deadline_at

                # 规则 3：批次满了就返回，不再看后面的队列。
                if len(batch) >= self.config.max_batch_size:
                    return batch
                if tokens + head.est_tokens > self.config.max_batch_tokens:
                    # 队头太大放不进这一批：如果这是交互请求且批次为空，
                    # 仍然让它单独发车，否则会永远卡住——它自己就超预算，
                    # 后面再怎么等也凑不出能装下它的一批。
                    # M0 后补充：已过期的普通/后台请求也享受同样的"单独发车"兜底。
                    if not batch and (priority_index == Priority.INTERACTIVE or expired):
                        queue.popleft()
                        return [head]
                    return batch

                # 规则 4：交互请求配额用完，跳过交互队列，把槽位留给后面的优先级。
                if priority_index == Priority.INTERACTIVE and interactive_count >= interactive_limit:
                    break

                # 规则 2：普通/后台请求的聚合窗口。
                # 已过期的请求跳过窗口：聚合的目的是"凑成一批更划算"，
                # 而它已经违约了，再等只会把违约变成超时。
                if (
                    priority_index != Priority.INTERACTIVE
                    and not expired
                    and waited_ms < self.config.min_wait_ms
                ):
                    if not batch:
                        # 队头还没等够：跳出本队列，继续看下一个优先级。
                        # 为什么不是 return []：如果一直有"刚到"的普通请求，
                        # 它们会把后面的后台请求永久挡住（饿死）。
                        # 注意这里是 break 不是 continue——continue 只回到
                        # 同一个 while 的队头，永远走不到下一个优先级。
                        break
                    # 已经有可发的请求了，先把它们发走，不陪等。
                    return batch

                queue.popleft()
                batch.append(head)
                tokens += head.est_tokens
                if priority_index == Priority.INTERACTIVE:
                    interactive_count += 1

                # 规则 2 的另一半：等太久就不再等聚合，立即发车。
                if waited_ms >= self.config.max_wait_ms:
                    return batch

        return batch

    def snapshot(self) -> dict[str, int]:
        """返回各队列的排队长度，用于看板和测试。

        返回
        ----
        dict[str, int]
            键为 interactive / normal / batch / total。
        """
        return {
            "interactive": len(self._queues[int(Priority.INTERACTIVE)]),
            "normal": len(self._queues[int(Priority.NORMAL)]),
            "batch": len(self._queues[int(Priority.BATCH)]),
            "total": self.pending_count(),
        }
