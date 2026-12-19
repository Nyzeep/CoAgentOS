"""
trace2mermaid 的离线自检。

特点：**不依赖内核、不依赖探针、不依赖真实运行**。
事件列表是手写的，等价于 Bus 跑完一轮之后写出的 trace.jsonl。

    uv run python -m pytest sysdoctor/tests/test_trace2mermaid.py -q

四条用例分别对应四项承诺：
    1. 回复画成虚线，请求画成实线；
    2. 证据剔除事件进图（护栏生效的证据）；
    3. 甘特图按"真正干活的人"分泳道，而不是按发起方；
    4. 没有 task_end 的任务也要画出来并标注未结束。
"""

import json
import xml.etree.ElementTree as ET
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core import trace2mermaid as t2m      # noqa: E402


def _events() -> list[dict]:
    """一份最小但完整的一轮交互。

    时间戳用整数秒，方便心算：任务从 1003 开始、1103.5 结束，共 100.5 秒。
    """
    return [
        {"ts": 1000.0, "ev": "agent_start", "name": "planner"},
        {"ts": 1001.0, "ev": "agent_start", "name": "storage_analyst"},
        {"ts": 1002.0, "ev": "msg", "id": 1, "frm": "planner",
         "to": "storage_analyst", "kind": "task", "reply_to": None},
        {"ts": 1003.0, "ev": "task_start", "id": 1, "frm": "planner", "kind": "task"},
        {"ts": 1005.0, "ev": "board_put", "task_id": "t1"},
        {"ts": 1103.0, "ev": "msg", "id": 2, "frm": "storage_analyst",
         "to": "planner", "kind": "task_reply", "reply_to": 1},
        {"ts": 1103.5, "ev": "task_end", "id": 1, "status": "ok"},
        {"ts": 1104.0, "ev": "evidence_dropped", "name": "storage_analyst",
         "findings_dropped": 1, "evidence_dropped": 2},
    ]


# ══════════════════════════════════════════════════════════════════
# 时序图
# ══════════════════════════════════════════════════════════════════


def test_sequence_uses_solid_for_request_and_dashed_for_reply():
    """请求 -> 实线，回复 ->> 虚线：答辩时一眼能区分谁在回答。"""
    text = t2m.sequence(_events())

    assert "sequenceDiagram" in text
    assert "participant planner" in text
    assert "planner->>storage_analyst: task" in text
    assert "storage_analyst-->>planner: task_reply" in text


def test_sequence_renders_evidence_dropped_as_note():
    """证据剔除是代码行为不是消息，但必须出现在图里。"""
    text = t2m.sequence(_events())

    assert "Note over storage_analyst" in text
    assert "剔除证据 2 条" in text


def test_sequence_hides_internal_stop_message():
    """退出哨兵是实现细节，不能画进图里。

    真实跑一轮 bus 时，agent.stop() 会给自己发一条 __stop__，
    bus.log 照样记账。如果不过滤，每条泳道末尾都会多一根自环箭头，
    读图的人会以为系统在自己给自己派活。
    """
    events = _events() + [
        {"ts": 1105.0, "ev": "msg", "id": 3, "frm": "storage_analyst",
         "to": "storage_analyst", "kind": "__stop__", "reply_to": None},
    ]
    text = t2m.sequence(events)

    assert "__stop__" not in text
    assert "task_reply" in text


def test_sequence_respects_limit():
    """超过上限时只画前 N 条，并明确告知被截断。"""
    text = t2m.sequence(_events(), limit=1)

    assert text.count("-->>") + text.count("->>") == 1
    assert "已达 1 条上限" in text


# ══════════════════════════════════════════════════════════════════
# 甘特图
# ══════════════════════════════════════════════════════════════════


def test_gantt_groups_by_agent_that_did_the_work():
    """任务条必须挂在接收方（真正干活的）名下，而不是调度方名下。

    task_start 只记了 frm，接收方要从 msg 事件反查；
    查错的话甘特图会把所有活都算到 Planner 头上，看不出并行。
    """
    text = t2m.gantt(_events())

    assert "section storage_analyst" in text
    assert "section planner" not in text

    # 起点是第一个事件（1000s），任务从 1003s 开始 → 相对 3000ms；
    # 结束 1103.5s → 时长 100500ms。
    assert "t1, 3000, 100500ms" in text


def test_gantt_marks_unfinished_task():
    """没有 task_end（进程被杀）的任务也要画出来，否则图上直接消失。"""
    # 只保留到 board_put：模拟 agent 写完黑板就被杀，连回信都没有。
    events = _events()[:5]
    text = t2m.gantt(events)

    assert "未结束" in text
    # 结束时间取最后一个事件（1005s），任务从 1003s 开始 → 2000ms。
    assert "t1, 3000, 2000ms" in text


# ══════════════════════════════════════════════════════════════════
# 端到端：文件 → Markdown
# ══════════════════════════════════════════════════════════════════


def test_render_file_writes_both_diagrams(tmp_path):
    """读 jsonl、写出 .md，两个代码块都要在。"""
    trace = tmp_path / "trace.jsonl"
    # "\n".join(生成器) 是"把一堆字符串用换行连起来"的固定写法。
    # 括号里那个 (json.dumps(e) for e in _events()) 是**生成器表达式**：
    # 和列表推导式长得像，但它不一次性造出整个列表，而是一个一个地产出，
    # 所以适合直接喂给 join / sum 这类"边收边用"的函数。
    trace.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in _events()),
        encoding="utf-8",
    )
    out = tmp_path / "trace.md"

    text = t2m.render_file(str(trace), str(out))

    assert "sequenceDiagram" in text
    assert "gantt" in text
    assert out.read_text(encoding="utf-8") == text


def test_render_ignores_older_runs_in_appended_trace():
    """同一 trace 追加多轮实验时，可视化只画最后一轮，不混入历史轮次。"""
    old = [
        {"ts": 1.0, "ev": "run_start"},
        {"ts": 1.1, "ev": "msg", "id": 1, "frm": "user", "to": "old_planner",
         "kind": "job", "reply_to": None},
        {"ts": 1.2, "ev": "msg", "id": 2, "frm": "old_planner", "to": "user",
         "kind": "job_reply", "reply_to": 1},
        {"ts": 1.3, "ev": "run_end"},
    ]
    new = [
        {"ts": 2.0, "ev": "run_start"},
        {"ts": 2.1, "ev": "msg", "id": 3, "frm": "user", "to": "planner",
         "kind": "job", "reply_to": None},
        {"ts": 2.2, "ev": "msg", "id": 4, "frm": "planner", "to": "user",
         "kind": "job_reply", "reply_to": 3},
        {"ts": 2.3, "ev": "run_end"},
    ]

    text = t2m.render(old + new)

    assert "old_planner" not in text
    assert "user->>planner: job" in text


def test_trace2svg_and_compare_ignore_older_runs():
    """SVG 甘特图与对比图同样只取最后一轮，旧任务不会残留成幽灵行。"""
    from sysdoctor_core.trace2svg import render as render_svg
    from sysdoctor_core.trace_compare_svg import render as render_compare

    old_run = [
        {"ts": 0.0, "ev": "run_start"},
        {"ts": 0.1, "ev": "task_start", "task": "t_resource", "deps": []},
        {"ts": 0.9, "ev": "task_end", "task": "t_resource", "state": "done"},
        {"ts": 1.0, "ev": "run_end"},
    ]
    new_run = [
        {"ts": 2.0, "ev": "run_start"},
        {"ts": 2.1, "ev": "task_start", "task": "t_disk", "deps": []},
        {"ts": 2.9, "ev": "task_end", "task": "t_disk", "state": "done"},
        {"ts": 3.0, "ev": "run_end"},
    ]

    single = render_svg(old_run + new_run)
    assert "Disk" in single
    assert "Resource" not in single

    compare = render_compare(old_run + new_run, old_run + new_run)
    ET.fromstring(compare)
    assert "Disk" in compare
    assert "Resource" not in compare


def test_trace2svg_renders_parallel_gantt(tmp_path):
    """SVG 是离线可视化：即使没有 Mermaid 渲染器，也能直接看到并行区间。"""
    from sysdoctor_core.trace2svg import render

    events = [
        {"ev": "task_start", "task": "t_resource", "ts": 10.0},
        {"ev": "task_start", "task": "t_disk", "ts": 10.1},
        {"ev": "task_end", "task": "t_resource", "ts": 11.0},
        {"ev": "task_end", "task": "t_disk", "ts": 11.1},
    ]

    svg = render(events)

    assert svg.startswith("<svg")
    ET.fromstring(svg)  # 手写 SVG 必须是合法 XML，否则打包进材料后可能打不开。
    assert "Resource" in svg
    assert "Disk" in svg
    assert "peak parallelism 2" in svg


def test_trace_compare_svg_renders_shared_axis_panels():
    """串/并行共用时间轴，才能直观看出加速来自分析波次重叠。"""
    from sysdoctor_core.trace_compare_svg import render

    serial = [
        {"ev": "task_start", "task": "t_resource", "ts": 0.0},
        {"ev": "task_end", "task": "t_resource", "ts": 1.0},
        {"ev": "task_start", "task": "t_disk", "ts": 1.0},
        {"ev": "task_end", "task": "t_disk", "ts": 2.0},
    ]
    parallel = [
        {"ev": "task_start", "task": "t_resource", "ts": 0.0},
        {"ev": "task_start", "task": "t_disk", "ts": 0.1},
        {"ev": "task_end", "task": "t_resource", "ts": 1.0},
        {"ev": "task_end", "task": "t_disk", "ts": 1.1},
    ]

    svg = render(serial, parallel, summary="serial 2.00 s · parallel 1.10 s")

    ET.fromstring(svg)
    assert "Serial execution" in svg
    assert "Parallel execution" in svg
    assert "parallel finish" in svg
    assert "serial 2.00 s" in svg
    assert svg.count("Resource") == 2  # 两个面板各一行，图例不应重复任务名
