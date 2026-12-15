"""把 DAG task_start/task_end 直接渲染成离线 SVG 甘特图。

Mermaid 适合贴进支持它的 Markdown；SVG 不依赖渲染插件，打包、打印或放进演示视频
都能打开。这里只画 DAG 任务条，不画消息时序：并行证据最重要的是时间重叠。
"""

from __future__ import annotations

from html import escape
from pathlib import Path

WIDTH = 1000
LEFT = 150
RIGHT = 40
TOP = 52
ROW_H = 30
BOTTOM = 48

PALETTE = {
    "t_resource": "#4f8fd3",
    "t_disk": "#4f8fd3",
    "t_network": "#4f8fd3",
    "t_log": "#4f8fd3",
    "t_diag": "#8064c6",
    "t_review": "#d99041",
    "t_report": "#4aa56f",
}


def intervals(events: list[dict]) -> list[tuple[str, float, float]]:
    """提取完整 DAG 任务区间；缺 start/end 的任务不画，避免虚构时长。"""
    starts: dict[str, float] = {}
    ends: dict[str, float] = {}
    order: list[str] = []
    for event in events:
        task = event.get("task")
        if not task:
            continue
        if event.get("ev") == "task_start":
            starts[task] = float(event["ts"])
            if task not in order:
                order.append(task)
        elif event.get("ev") == "task_end":
            ends[task] = float(event["ts"])
    return [(task, starts[task], ends[task]) for task in order if task in starts and task in ends]


def render(events: list[dict], *, title: str = "SysDoctor parallel timeline") -> str:
    """把 trace events 渲染成 SVG 字符串。时间轴单位固定为毫秒。"""
    rows = intervals(events)
    if not rows:
        raise ValueError("trace 中没有完整 DAG task_start/task_end 区间")

    start = min(row[1] for row in rows)
    end = max(row[2] for row in rows)
    span = max(end - start, 1e-9)
    width = WIDTH
    plot_w = width - LEFT - RIGHT
    height = TOP + len(rows) * ROW_H + BOTTOM

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#fbfbfd"/>',
        f'<text x="{LEFT}" y="28" font-family="sans-serif" font-size="18" font-weight="600" fill="#20242a">{escape(title)}</text>',
    ]

    # 五条竖向网格线让读者不用数像素也能估计时间比例。
    for index in range(5):
        ratio = index / 4
        x = LEFT + plot_w * ratio
        ms = span * ratio * 1000
        parts.extend([
            f'<line x1="{x:.1f}" y1="{TOP - 8}" x2="{x:.1f}" y2="{height - BOTTOM + 6}" stroke="#d8dce3" stroke-width="1"/>',
            f'<text x="{x:.1f}" y="{height - 20}" text-anchor="middle" font-family="monospace" font-size="11" fill="#666d78">{ms:.0f} ms</text>',
        ])

    for index, (task, begin, finish) in enumerate(rows):
        y = TOP + index * ROW_H
        x = LEFT + (begin - start) / span * plot_w
        w = max((finish - begin) / span * plot_w, 2.0)  # 太短的任务也要保留可见性，2px 不用于计时
        color = PALETTE.get(task, "#697386")
        parts.extend([
            f'<text x="{LEFT - 10}" y="{y + 18}" text-anchor="end" font-family="monospace" font-size="12" fill="#30363f">{escape(task)}</text>',
            f'<rect x="{x:.1f}" y="{y + 5}" width="{w:.1f}" height="18" rx="4" fill="{color}"/>',
            f'<text x="{min(x + w + 6, width - 72):.1f}" y="{y + 19}" font-family="monospace" font-size="11" fill="#4b525d">{(finish - begin) * 1000:.0f}ms</text>',
        ])

    peak = _peak(rows)
    parts.append(
        f'<text x="{width - RIGHT}" y="28" text-anchor="end" font-family="sans-serif" font-size="13" fill="#4b525d">peak parallel: {peak}</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _peak(rows: list[tuple[str, float, float]]) -> int:
    """扫描任务区间重叠数；只用于图上标注，和 trace_eval 的口径同源。"""
    points = [(begin, 1) for _, begin, _ in rows] + [(end, -1) for _, _, end in rows]
    current = peak = 0
    # 同一时刻先扣结束再加开始，避免首尾相接被误算成重叠。
    for _, delta in sorted(points, key=lambda item: (item[0], item[1])):
        current += delta
        peak = max(peak, current)
    return peak


def render_file(trace_path: str | Path, out_path: str | Path, *, title: str = "SysDoctor parallel timeline") -> str:
    """读取 trace.jsonl 并写 SVG；返回输出路径，便于评测脚本记录。"""
    from sysdoctor_core.trace2mermaid import load

    text = render(load(str(trace_path)), title=title)
    Path(out_path).write_text(text, encoding="utf-8")
    return str(out_path)
