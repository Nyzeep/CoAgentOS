"""
trace → Mermaid —— 把 trace.jsonl 画成时序图和甘特图。

为什么需要这个文件：
    trace 是纯文本，一次巡检几十上百行，肉眼只能看出"发生过什么"，
    看不出"谁在等谁""哪几段是并行的"。而这两件事恰恰是本项目的得分点：
    赛题要求多智能体协作，答辩时必须能证明"确实并行、确实有双向交互"。

    用 Mermaid 而不是 matplotlib / graphviz：
        1. Mermaid 是纯文本，可以直接贴进 Markdown 和 PPT；
        2. 不引第三方依赖（matplotlib 要装、还要处理中文字体）；
        3. 生成的 .md 和 trace.jsonl 一起进仓库，谁都能复现。

输入：bus.log() 写出的 jsonl，事件名固定为下面 7 种
    agent_start      {name}
    agent_stop       {name}
    task_start       {id, frm, kind}
    board_put        {task_id}
    task_end         {id, status}
    task_error       {id, kind, err}
    evidence_dropped {name, findings_dropped, evidence_dropped}
    msg              {id, frm, to, kind, reply_to}

输出：一段 Markdown，含两个 ```mermaid 代码块（时序图 + 甘特图）。

用法：
    uv run python -m sysdoctor_core.trace2mermaid trace.jsonl
    uv run python -m sysdoctor_core.trace2mermaid trace.jsonl -o deploy/trace.md
"""

import argparse
import json
from collections import defaultdict

from sysdoctor_core.trace_eval import select_run

# argparse：标准库的命令行参数解析，本文件作为模块直接运行时用。
# 不用 click：只有三个参数，标准库够用，少一个依赖。
#
# json：读 trace.jsonl、以及在 _safe() 里做兜底序列化。
#
# defaultdict：按 agent 分组的甘特图会用到。
# 用普通 dict 每次要写 setdefault(key, [])，容易漏。
#
# select_run：和 trace_eval 共用“多轮追加 trace 只取最后一轮”的切分口径，
# 避免可视化把历史实验和本轮混在同一张图里（trace_eval 不反向 import 本模块，无环）。

# ── 画图时的两个常量 ──────────────────────────────────────────────

# 甘特图里每个任务的 id 前缀。
# Mermaid 的任务 id 不能以数字开头，而 msg.id 是整数，所以要加个字母。
_TASK_PREFIX = "t"

# 时序图最多画多少条消息。超出的部分整段不画，而不是画一半。
# 依据：一张图上超过 500 条箭头，人眼已经看不出结构，渲染也会卡；
# 而一次 S8 场景的消息量在 20~60 条，远低于这个值。
DEFAULT_LIMIT = 500

# 内部消息：不进图。
# 目前只有 base.py 的退出哨兵 "__stop__"。它是实现细节，
# 画出来会让每条泳道末尾都多一根"自己发给自己"的箭头，
# 读图的人会以为系统在自循环。
_INTERNAL_KINDS = frozenset({"__stop__"})


def _safe(text: str) -> str:
    """把一段文本处理成 Mermaid 能安全显示的形式。

    text : 任意文本（消息类型、错误信息等）
    返回 : 单行文本

    Mermaid 的分号是语句分隔符，出现在消息正文里会让整张图解析失败；
    换行同理。所以这里统一换成中文标点，而不是加引号转义
    （不同版本的 Mermaid 对转义支持不一致，换标点最稳）。
    """
    return str(text).replace("\n", " ").replace(";", "，").strip()


def load(path: str) -> list[dict]:
    """读 trace.jsonl。

    path : trace 文件路径，由 Bus(trace_path) 写入
    返回 : 事件字典列表，按原文件顺序

    容错：空行跳过，单行解析失败也跳过而不是抛异常。
    理由：trace 是崩溃前的最后证据，格式坏一行不该让整份文件作废；
    直接用 json.load 会在任何一行损坏时全军覆没。
    """
    events: list[dict] = []

    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    return events


def sequence(events: list[dict], *, limit: int = DEFAULT_LIMIT) -> str:
    """生成 Mermaid 时序图。

    events : load() 的返回值
    limit  : 最多画多少条消息
    返回   : "sequenceDiagram" 开头的多行字符串

    两个画法约定：
        1. 请求用实线 ->>，回复（kind 以 _reply 结尾）用虚线 -->>，
           一眼能看出哪条是"回答"；
        2. 证据剔除事件画成 Note，它是代码行为不是消息，
           但必须出现在图里——这是"护栏生效"的证明。
    """
    # 参与者要从三类字段里找：msg 的 frm/to，agent_start 的 name。
    # 只收集出现过的名字，避免图上出现一条空泳道。
    #
    # 花括号里写 for 是**集合推导式**：边遍历边收集，重复的自动去重
    # （用方括号就是列表，会有重复名字）。
    # 这里套了两层 for：外层走事件，内层走三个字段名。
    # isinstance(x, str) 用来跳过缺失字段（.get 返回 None）和非字符串值。
    names = sorted(
        {
            event[key]
            for event in events
            for key in ("frm", "to", "name")
            if isinstance(event.get(key), str)
        }
    )

    lines = ["sequenceDiagram", "    autonumber"]
    # autonumber 让每条消息带序号，答辩讲"第 3 步到第 7 步"时不用数格子。
    lines += [f"    participant {name}" for name in names]

    drawn = 0

    # 单次遍历而不是先筛 msg 再筛 Note：
    # 分开筛会把 Note 全部堆到图尾，时序关系就错了。
    for event in events:
        kind = event.get("ev")

        if kind == "msg":
            if drawn >= limit:
                continue

            msg_kind = str(event.get("kind", "?"))
            if msg_kind in _INTERNAL_KINDS:
                # 退出哨兵不计入 limit，否则 500 条上限会被内部消息占掉名额。
                continue

            sender = event.get("frm")
            receiver = event.get("to")
            if not sender or not receiver:
                continue

            arrow = "-->>" if msg_kind.endswith("_reply") else "->>"
            lines.append(f"    {sender}{arrow}{receiver}: {_safe(msg_kind)}")
            drawn += 1

        elif kind == "evidence_dropped":
            # findings_dropped / evidence_dropped 用 .get 兜底：
            # 这个事件是 base.py 后加的，老 trace 里可能只有 name。
            findings = event.get("findings_dropped", 0)
            evidence = event.get("evidence_dropped", 0)
            lines.append(
                f"    Note over {_safe(event.get('name', '?'))}: "
                f"剔除证据 {evidence} 条/结论 {findings} 条"
            )

    if drawn > 0 and drawn == limit:
        # 只有真的画满了才提示，否则每张图都会多一行废话。
        lines.append(f"    Note over {names[0] if names else '?'}: 已达 {limit} 条上限，后续消息未绘制")

    return "\n".join(lines)


def _owners(events: list[dict]) -> dict[int, str]:
    """从 msg 事件里反查"每个任务是谁在处理"。

    events : 事件列表
    返回   : {msg_id: agent_name}

    为什么需要反查：task_start 只记了 id 和 frm（发起方），
    真正干活的 to（接收方）只出现在 msg 上。甘特图要按"谁在忙"分泳道，
    就得把这两个事件按 id 拼起来。
    """
    owners: dict[int, str] = {}

    for event in events:
        if event.get("ev") == "msg" and event.get("kind") == "task":
            msg_id = event.get("id")
            if isinstance(msg_id, int):
                owners[msg_id] = str(event.get("to", "unknown"))

    return owners


def gantt(events: list[dict], *, title: str = "SysDoctor 任务时间线") -> str:
    """生成 Mermaid 甘特图（每个 agent 一条泳道）。

    events : load() 的返回值
    title  : 图标题
    返回   : "gantt" 开头的多行字符串

    时间轴用"相对第一事件的毫秒数"，而不是绝对时间：
        绝对时间要写 dateFormat + 时区，跨机器跑一次就变一次；
        相对时间在任何机器上都长一个样，也方便横向比两轮运行的差异。
    """
    if not events:
        # 空 trace 不要生成非法的空 gantt，直接给一行注释让它仍是合法 Mermaid。
        return "gantt\n    title 无事件\n    dateFormat x\n    axisFormat %s\n    %% trace 为空"

    # 起点取最早事件的时间戳。浮点秒 ×1000 转毫秒，
    # Mermaid 的 dateFormat x 认的就是毫秒。
    start_base = min(event.get("ts", 0.0) for event in events)
    last_ts = max(event.get("ts", 0.0) for event in events)

    owners = _owners(events)

    # spans: msg_id -> [开始毫秒, 结束毫秒或 None]
    spans: dict[int, list] = {}

    for event in events:
        name = event.get("ev")
        msg_id = event.get("id")

        if name == "task_start" and isinstance(msg_id, int):
            # 用 setdefault 而不是直接赋值：理论上一个任务只 start 一次，
            # 但重试场景下可能出现两次，保留第一次的时间才反映真实等待。
            spans.setdefault(msg_id, [event.get("ts", start_base), None])
        elif name == "task_end" and isinstance(msg_id, int) and msg_id in spans:
            spans[msg_id][1] = event.get("ts", last_ts)

    if not spans:
        return f"gantt\n    title {_safe(title)}\n    dateFormat x\n    axisFormat %s\n    %% 无任务事件"

    # 按 agent 分组，组内保持事件顺序（dict 从 Python 3.7 起保序）。
    by_agent: dict[str, list[tuple[int, list]]] = defaultdict(list)
    for msg_id, span in spans.items():
        by_agent[owners.get(msg_id, "unknown")].append((msg_id, span))

    lines = [
        "gantt",
        f"    title {_safe(title)}",
        "    dateFormat x",       # x = 毫秒时间戳，这里传的是相对值
        "    axisFormat %s",       # 轴标签显示秒数
    ]

    for agent in sorted(by_agent):
        lines.append(f"    section {_safe(agent)}")

        for msg_id, (began, ended) in by_agent[agent]:
            # 没有 task_end 的任务（进程被杀、异常退出）拉到最后一个事件，
            # 并在名字上标出来——图上一个突然断掉的条，比"消失"更容易发现问题。
            unfinished = ended is None
            end_ts = last_ts if unfinished else ended

            start_ms = max(0, round((began - start_base) * 1000))
            duration_ms = max(1, round((end_ts - began) * 1000))
            # duration 最小 1ms：Mermaid 对 0 宽度任务的处理各版本不一致，
            # 给个 1ms 能保证条一定画得出来。

            label = f"任务 #{msg_id}"
            if unfinished:
                label += "（未结束）"

            lines.append(
                f"    {label} :{_TASK_PREFIX}{msg_id}, {start_ms}, {duration_ms}ms"
            )

    return "\n".join(lines)


def render(events: list[dict], *, title: str = "SysDoctor 任务时间线",
           limit: int = DEFAULT_LIMIT) -> str:
    """把两张图拼成一份可以贴进文档的 Markdown。

    events : load() 的返回值
    title  : 甘特图标题
    limit  : 时序图消息上限
    返回   : Markdown 文本

    多轮实验共用一个文件时只画最后一轮：Bus 是追加写，旧轮次不应该出现在
    本轮时间线里；没有 run_start 的旧 trace 由 select_run 原样返回。
    """
    events = select_run(events)
    return (
        "# trace 可视化\n\n"
        "## 时序图（谁和谁说了什么）\n\n"
        f"```mermaid\n{sequence(events, limit=limit)}\n```\n\n"
        "## 甘特图（谁在哪段时间忙着）\n\n"
        f"```mermaid\n{gantt(events, title=title)}\n```\n"
    )


def render_file(trace_path: str, out_path: str | None = None, *,
                title: str = "SysDoctor 任务时间线", limit: int = DEFAULT_LIMIT) -> str:
    """读 trace、生成 Markdown、可选写文件。

    trace_path : trace.jsonl 路径
    out_path   : 输出 .md 路径；None 表示只返回不写
    title      : 甘特图标题
    limit      : 时序图消息上限
    返回        : Markdown 文本（即使写了文件也返回，方便调用方直接打印）
    """
    events = load(trace_path)
    text = render(events, title=title, limit=limit)

    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)

    return text


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    argv : 参数列表，None 表示读 sys.argv[1:]
    返回 : 进程退出码，0 表示成功

    用法示例：
        uv run python -m sysdoctor_core.trace2mermaid trace.jsonl -o trace.md
    """
    parser = argparse.ArgumentParser(description="把 trace.jsonl 画成 Mermaid 时序图与甘特图")
    parser.add_argument("trace", help="trace.jsonl 路径")
    parser.add_argument("-o", "--out", help="输出 .md 路径；省略则打印到屏幕")
    parser.add_argument("--title", default="SysDoctor 任务时间线", help="甘特图标题")
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"时序图最多画多少条消息（默认 {DEFAULT_LIMIT}）",
    )
    args = parser.parse_args(argv)

    text = render_file(args.trace, args.out, title=args.title, limit=args.limit)

    if not args.out:
        print(text)

    return 0


# 这一行的意思是：只有"直接运行这个文件"时才执行下面的代码。
# 被别的模块 import 时（比如测试 import 它），__name__ 不等于 "__main__"，
# 于是这段不执行——否则测试一导入就会去读命令行参数然后报错。
#
# raise SystemExit(main()) 把 main() 的返回值（0 或非 0）当作进程退出码，
# 等价于 sys.exit(main())，只是不用额外 import sys。
if __name__ == "__main__":
    raise SystemExit(main())
