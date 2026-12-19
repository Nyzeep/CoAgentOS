"""
trace 评测器 —— 把 JSONL trace 变成比赛评分能直接使用的证据。

它回答四件事：
    1. 有没有不少于 4 种智能体；
    2. 最多有多少个子任务真的同时在跑；
    3. 有多少对不同类型的智能体发生了双向交互；
    4. 依赖约束有没有被破坏，以及串行/并行到底节省了多少时间。

为什么单独放在 sysdoctor_core：
    eval/*.py 只是命令行入口；真正的解析逻辑放在包里，测试和其他工具可以直接 import。
    这样不会把"评分口径"复制到多个脚本里。评分口径如果分叉，展示数据就会互相打架。

trace 格式见 docs/SysDoctor.md：
    每行一个 JSON 对象，至少含 ts / ev 两个字段。
"""

from __future__ import annotations

# annotations：让类型注解在运行时不立刻求值。
# 这是 Python 的"延迟注解"语法糖，能避免前向引用麻烦，也让 dict[str, ...] 这类写法更轻。

import json
from collections.abc import Iterable
from dataclasses import dataclass

# dataclass：自动生成 __init__ / __repr__ / 相等比较。
# 评测结果本来只是"一捆字段"，手写构造函数没有信息量，交给语法糖更合适。


@dataclass(frozen=True)
class TaskInterval:
    """一个子任务的时间区间。

    frozen=True 表示创建后不能改字段。trace 是历史证据，
    评测时不该有人"顺手修一下"，所以用不可变对象把意图写进类型里。
    """

    task: str
    start: float
    end: float | None
    state: str
    deps: tuple[str, ...]


@dataclass(frozen=True)
class CheckResult:
    """一项比赛要求的检查结果。"""

    name: str
    passed: bool
    detail: str


# ── 读取与切片 ────────────────────────────────────────────────────


def load_trace(path: str) -> list[dict]:
    """读取 JSONL trace，返回事件列表。

    path : trace 文件路径
    返回 : 按文件顺序排列的事件字典

    空行直接跳过；坏行不静默吞掉，而是在 ValueError 中带出行号。
    评测数据如果坏掉，继续算只会得到"看起来合理但错误"的结论。
    """
    events: list[dict] = []
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno} 不是合法 JSONL：{exc}") from exc
    return events


def select_run(events: list[dict]) -> list[dict]:
    """从一段 trace 中切出最后一次完整运行。

    Bus 打开 trace 文件时使用 append（追加）模式：同一个文件可能包含多轮实验。
    如果直接全量统计，峰值并发会把上一轮和这一轮混在一起，得出虚假的高并发。

    规则：
        1. 有 run_start/run_end 标记时，只保留最后一对标记之间的事件；
        2. 没有标记时返回全部事件（兼容旧 trace）；
        3. 推荐评测脚本每次使用独立 trace 文件，本函数只是防呆。
    """
    starts = [i for i, ev in enumerate(events) if ev.get("ev") == "run_start"]
    if not starts:
        return events

    start = starts[-1]
    end = next(
        (i for i in range(start + 1, len(events)) if events[i].get("ev") == "run_end"),
        len(events) - 1,
    )
    return events[start : end + 1]


# ── 元数据抽取 ────────────────────────────────────────────────────


def role_of(name: object) -> str:
    """把消息里的 agent 名字整理成"角色类型"。

    当前命名就是角色名（storage_analyst）；以后如果出现 storage_analyst#2 或
    storage_analyst@node1 这类实例名，也只取实例编号前面的部分。

    object 进来、str 出去：trace 是外部数据，不能假设字段类型永远正确。
    """
    text = str(name or "")
    return text.split("@", 1)[0].split("#", 1)[0]


def agent_types(events: Iterable[dict], *, include_user: bool = False) -> list[str]:
    """统计 trace 中出现过的智能体类型。

    依据是 msg 事件的 frm/to，而不是 task_start：
        task_start 只说明某个子任务运行了，不说明是哪个角色在处理；
        msg 才代表真正的智能体通信参与者。
    """
    ignored = {"user"} if not include_user else set()
    found = {
        role_of(ev.get(key))
        for ev in events
        if ev.get("ev") == "msg"
        for key in ("frm", "to")
        if role_of(ev.get(key)) and role_of(ev.get(key)) not in ignored
    }
    return sorted(found)


def task_intervals(events: Iterable[dict]) -> list[TaskInterval]:
    """把 task_start/task_end 事件配成时间区间。

    只信任带 task 字段的事件。base.py 里还有另一类 task_start，
    它记录的是消息 id，不代表 DAG 子任务；混进来会把评测口径污染掉。

    同一个任务因动态依赖重跑时，保留最后一次 start/end。
    这符合 docs/SysDoctor.md 中"重跑节点按最后一次计算"的口径。
    """
    starts: dict[str, float] = {}
    ends: dict[str, tuple[float, str]] = {}
    deps: dict[str, tuple[str, ...]] = {}

    for ev in events:
        task = ev.get("task")
        if not task:
            continue
        if ev.get("ev") == "task_start":
            starts[task] = float(ev.get("ts", 0.0))
            deps[task] = tuple(ev.get("deps") or ())
        elif ev.get("ev") == "task_end":
            ends[task] = (float(ev.get("ts", 0.0)), str(ev.get("state", "unknown")))
        elif ev.get("ev") == "task_skip":
            # 跳过也是终态，计入区间结束，避免被视为 unfinished 而污染并发统计。
            ends[task] = (float(ev.get("ts", 0.0)), "skipped")

    return sorted(
        (
            TaskInterval(
                task=task,
                start=start,
                end=ends.get(task, (None, "unfinished"))[0],
                state=ends.get(task, (None, "unfinished"))[1],
                deps=deps.get(task, ()),
            )
            for task, start in starts.items()
        ),
        key=lambda item: item.start,
    )


def peak_parallel(intervals: Iterable[TaskInterval]) -> int:
    """计算最大并发子任务数。

    把每个任务的开始/结束都看成时间轴上的一个点：
        开始 +1，结束 -1，扫描过程中的最大值就是峰值并发。

    排序 key 里的第二个值故意让 end（-1）排在 start（+1）前面：
    如果两个任务刚好在同一微秒交接，先结束旧任务再开始新任务，
    不会把瞬时的 2 误报成并发 2。
    """
    points = [
        point
        for item in intervals
        for point in (
            (item.start, 1),
            *(([(item.end, -1)] if item.end is not None else [])),
        )
    ]
    current = peak = 0
    for _, delta in sorted(points, key=lambda point: (point[0], point[1])):
        current += delta
        peak = max(peak, current)
    return peak


def interaction_pairs(
    events: Iterable[dict],
    *,
    include_user: bool = False,
) -> list[tuple[str, str]]:
    """统计发生过双向交互的智能体类型对。

    "双向"不是靠名字猜，而是靠 reply_to 对账：
        A 发出 id=7 的请求，B 回了 reply_to=7，
        才能确认 A ↔ B 真的完成了一次双向交互。

    参数
    ----
    events : Iterable[dict]
        trace 事件流。
    include_user : bool
        是否把 `user ↔ planner` 算进交互对。默认 False：
        赛题统计的是“不同类型智能体之间”的交互，用户不是智能体；
        把 user 算进去会虚增一对，掩盖智能体之间少了一对的问题
        （docs/SysDoctor.md 10.4 的示例脚本也排除了 user）。

    返回的是去重后的无序类型对；同一对交互 100 次也只算 1 对。
    """
    pending: dict[int, tuple[str, str]] = {}
    pairs: set[tuple[str, str]] = set()

    for ev in events:
        if ev.get("ev") != "msg":
            continue

        frm = role_of(ev.get("frm"))
        to = role_of(ev.get("to"))
        if not include_user and "user" in (frm, to):
            continue
        reply_to = ev.get("reply_to")

        if reply_to in pending:
            pending.pop(reply_to)
            if frm and to and frm != to:
                pairs.add(tuple(sorted((frm, to))))
        elif reply_to is None and ev.get("id") is not None:
            # 只有原始请求进 pending；回复没有配对对象时不会进入这里，
            # 因为 reply_to 不是 None。
            pending[int(ev["id"])] = (frm, to)

    return sorted(pairs)


def dependency_violations(events: Iterable[dict]) -> list[str]:
    """检查依赖顺序违例，返回可读的违例列表（空列表 = 无违例）。

    规则：一个任务 task_start 时，deps 里的每个依赖都必须已经结束（task_end 或 task_skip）。
    这里不要求依赖成功，只要求已经结束；成功/失败策略由 DAG 的 hard 字段决定。
    """
    ended: dict[str, float] = {}
    violations: list[str] = []

    for ev in events:
        # task_skip 也是终态：硬依赖失败被跳过时不会写 task_end，
        # 但下游的软依赖任务可以合法启动。
        if ev.get("ev") in {"task_end", "task_skip"} and ev.get("task"):
            ended[str(ev["task"])] = float(ev.get("ts", 0.0))
        elif ev.get("ev") == "task_start" and ev.get("task"):
            task = str(ev["task"])
            start = float(ev.get("ts", 0.0))
            for dep in ev.get("deps") or ():
                if dep not in ended:
                    violations.append(f"{task} 启动时依赖 {dep} 尚未结束")
                elif ended[dep] > start:
                    violations.append(f"{task} 启动早于依赖 {dep} 结束")

    return violations


# ── 汇总与评分 ────────────────────────────────────────────────────


def duration_ms(events: list[dict]) -> float:
    """计算一次运行的总耗时（毫秒）。

    优先使用 run_start/run_end，因为它们代表完整端到端流程；
    没有标记时退化为首末事件时间差。评测脚本应尽量写 run 标记，
    否则 agent 启动前的空闲时间也会混入总时长。
    """
    if not events:
        return 0.0
    start = next((ev["ts"] for ev in events if ev.get("ev") == "run_start"), events[0]["ts"])
    end = next(
        (ev["ts"] for ev in reversed(events) if ev.get("ev") == "run_end"),
        events[-1]["ts"],
    )
    return max(0.0, (float(end) - float(start)) * 1000.0)


def analyze_trace(events: list[dict], *, slice_run: bool = True) -> dict:
    """汇总一份 trace 的核心指标。

    slice_run=True 表示多轮实验共用一个文件时只看最后一轮。
    返回 dict 而不是自定义大对象：CLI、测试和后续 Markdown 报告都能直接序列化。
    """
    run_events = select_run(events) if slice_run else events
    intervals = task_intervals(run_events)
    # 原来同一个纯函数各调用两次（agent_types/interaction_pairs/dependency_violations），
    # 这里算一次复用，结果完全一致。
    types = agent_types(run_events)
    pairs = interaction_pairs(run_events)
    violations = dependency_violations(run_events)

    return {
        "event_count": len(run_events),
        "agent_types": types,
        "agent_type_count": len(types),
        "task_count": len(intervals),
        "peak_parallel": peak_parallel(intervals),
        "interaction_pairs": pairs,
        "interaction_pair_count": len(pairs),
        "dependency_violations": violations,
        "dependency_violation_count": len(violations),
        "assignment_count": sum(1 for ev in run_events if ev.get("ev") == "assign"),
        "duration_ms": duration_ms(run_events),
        "tasks": [item.__dict__ for item in intervals],
    }


def check_requirements(
    events: list[dict],
    *,
    min_agent_types: int = 4,
    min_parallel: int = 4,
    min_pairs: int = 3,
    min_assignments: int = 4,
) -> list[CheckResult]:
    """按比赛明面要求逐项检查。

    阈值默认取赛题原文，不把内部更高目标混进基础检查：
    先回答"是否满足硬性要求"，优化目标交给对比报告另算。
    """
    summary = analyze_trace(events)
    types = summary["agent_types"]
    pairs = [f"{a}↔{b}" for a, b in summary["interaction_pairs"]]
    violations = summary["dependency_violations"]

    return [
        CheckResult(
            "智能体类型数量",
            summary["agent_type_count"] >= min_agent_types,
            f"{summary['agent_type_count']} 种：{', '.join(types) or '无'}",
        ),
        CheckResult(
            "最大并发子任务数",
            summary["peak_parallel"] >= min_parallel,
            f"峰值 {summary['peak_parallel']} / 要求 {min_parallel}",
        ),
        CheckResult(
            "双向交互类型对",
            summary["interaction_pair_count"] >= min_pairs,
            f"{summary['interaction_pair_count']} 对：{', '.join(pairs) or '无'}",
        ),
        CheckResult(
            "依赖顺序",
            summary["dependency_violation_count"] == 0,
            "无违例" if not violations else "；".join(violations[:5]),
        ),
        CheckResult(
            "自动分配记录",
            summary["assignment_count"] >= min_assignments,
            f"{summary['assignment_count']} 条 / 要求 {min_assignments}",
        ),
    ]


def compare_durations(serial_events: list[dict], parallel_events: list[dict]) -> dict:
    """比较串行/并行两份 trace 的端到端耗时。

    返回字段都是原始数字，不提前四舍五入：
        CLI 可以格式化给人看，测试和报告生成器则需要精确值。
    """
    serial_ms = duration_ms(select_run(serial_events))
    parallel_ms = duration_ms(select_run(parallel_events))
    reduction = (serial_ms - parallel_ms) / serial_ms if serial_ms > 0 else 0.0

    return {
        "serial_ms": serial_ms,
        "parallel_ms": parallel_ms,
        "speedup": serial_ms / parallel_ms if parallel_ms > 0 else 0.0,
        "time_reduction": reduction,
        "time_reduction_pct": reduction * 100.0,
        "meets_20pct": reduction >= 0.20,
    }
