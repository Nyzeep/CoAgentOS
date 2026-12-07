"""把 M0 的一批压测报告（c*.json）汇总成一张 Markdown 表。

使用场景
--------
M0 并发扫描会产出很多份 JSON，例如：

    runs/m0/c1.json
    runs/m0/c2.json
    runs/m0/c4.json
    ...

手工一份份翻数字既慢又容易抄错。本模块做三件事：

    1. load_report  读一份报告 JSON；
    2. analyze_reports  把多份报告压成"一行一个并发点"的列表；
    3. render_markdown  渲染成可直接贴进交接文档的表格。

为什么必须兼容旧报告
--------------------
新字段（e2e 延迟、goodput_all、metrics）是逐步加进 loadgen 的，
磁盘上一定会同时存在"旧格式"和"新格式"的报告。
分析器遇到缺字段时必须填 None（表格里显示 "-"），**不能 KeyError**，
否则加一个字段就要回头重跑所有历史压测。

依赖
----
只用标准库（argparse / glob / json）。分析脚本不该引入任何第三方包。
"""

from __future__ import annotations

# argparse：标准库命令行解析，把 `--output out.md` 变成 Python 变量。
import argparse
# glob：按通配符展开文件路径，例如 "runs/m0/c*.json"。
# 用它可以一次喂多个并发点的报告，不必手工列文件名。
import glob
# json：读取 loadgen 落盘的报告。
import json
# Any：类型注解，表示"这里可以是任意类型"，主要用在报告这种嵌套字典上。
from typing import Any

# ── 表格列定义：改这里就能改表头与取数逻辑 ──────────────────────────────
#
# 每个元素是 (行字典键, 表头文字, 格式化方式)：
#   int  原样输出整数（并发、请求数、goodput）
#   pct  按百分比输出（成功率、前缀缓存命中率）
#   num  保留一位小数（延迟、吞吐）
#   raw  原样转字符串（SLO 阈值）
_COLUMNS: list[tuple[str, str, str]] = [
    ("concurrency", "并发", "int"),
    ("requests", "请求数", "int"),
    ("success_rate", "成功率", "pct"),
    ("ttft_p50", "TTFT P50 (ms)", "num"),
    ("ttft_p95", "TTFT P95 (ms)", "num"),
    ("tpot_mean", "TPOT 均值 (ms)", "num"),
    ("total_p50", "总延迟 P50 (ms)", "num"),
    ("total_p95", "总延迟 P95 (ms)", "num"),
    ("total_p99", "总延迟 P99 (ms)", "num"),
    ("output_tps", "输出吞吐 (tok/s)", "num"),
    ("req_tps", "请求吞吐 (req/s)", "num"),
    ("goodput", "Goodput (TTFT)", "int"),
    ("goodput_all", "Goodput (E2E)", "int"),
    ("e2e_slo", "E2E SLO (ms)", "raw"),
    ("prefix_cache_hit_rate", "前缀缓存命中率", "pct"),
]


def _deep_get(data: Any, *keys: str) -> Any:
    """按路径逐层取字典里的值，任何一层缺失或不是字典就返回 None。

    参数
    ----
    data : Any
        起点，通常是报告里的某个子字典。
    *keys : str
        要依次取出的键。`*keys` 是"可变位置参数"：
        调用时可以传任意个，函数内部收到的是一个元组。

    返回
    ----
    Any
        取到的值；路径断掉时返回 None。

    为什么不用 data["a"]["b"]：
        旧报告没有新字段，直接下标会抛 KeyError，整个分析中断。
        分析器的职责是"有多少显示多少"，缺失应当是 None 而不是崩溃。
    """
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        # dict.get 缺键时返回 None，而不是抛异常。
        current = current.get(key)
    return current


def load_report(path: str) -> dict:
    """读取一份 loadgen 报告 JSON。

    参数
    ----
    path : str
        JSON 文件路径，通常由 loadgen 的 `--output` 生成。

    返回
    ----
    dict
        报告内容。字段结构见 `hive.bench.loadgen.LoadReport`。

    失败行为
    --------
    文件不存在抛 FileNotFoundError；内容不是合法 JSON 抛 json.JSONDecodeError；
    顶层不是对象（例如是列表）抛 ValueError。
    读取阶段不吞异常：文件名写错时必须立刻报出来，而不是静默生成空表。
    """
    # with open(...) 会在块结束时自动关闭文件，
    # 即使 json.load 抛异常也不会泄漏文件句柄。with 语法首次讲解见 loadgen.py。
    with open(path, "r", encoding="utf-8") as fh:
        report = json.load(fh)

    if not isinstance(report, dict):
        raise ValueError(f"报告顶层必须是 JSON 对象：{path}")

    return report


def _extract_metrics(report: dict) -> dict:
    """从报告里找出 metrics 汇总块，找不到就返回空字典。

    参数
    ----
    report : dict
        一份报告。

    返回
    ----
    dict
        含 `prefix_cache_hit_rate` 等键的字典；缺失时是 {}。

    兼容性说明
    ----------
    metrics 可能放在顶层 `report["metrics"]`（新增字段的写法），
    也可能被 loadgen 塞进 `summary["metrics"]`；两种都接受。
    """
    metrics = report.get("metrics")
    if not isinstance(metrics, dict):
        metrics = _deep_get(report, "summary", "metrics")
    if not isinstance(metrics, dict):
        return {}
    return metrics


def _analyze_one(report: dict) -> dict:
    """把一份报告压成表格的一行。

    参数
    ----
    report : dict
        `load_report` 的返回值。

    返回
    ----
    dict
        键与 `_COLUMNS` 对应；旧报告缺失的字段填 None。
    """
    # or {} 是防御式写法：字段存在但值是 None 时也不会在后面 .get 崩溃。
    config = report.get("config") or {}
    summary = report.get("summary") or {}
    metrics = _extract_metrics(report)

    return {
        "concurrency": config.get("concurrency"),
        "requests": summary.get("requests"),
        "success_rate": summary.get("success_rate"),
        # 分位数在 loadgen 里是嵌套字典：summary["ttft_ms"]["p50"]。
        "ttft_p50": _deep_get(summary, "ttft_ms", "p50"),
        "ttft_p95": _deep_get(summary, "ttft_ms", "p95"),
        "tpot_mean": _deep_get(summary, "tpot_ms", "mean"),
        "total_p50": _deep_get(summary, "total_ms", "p50"),
        "total_p95": _deep_get(summary, "total_ms", "p95"),
        "total_p99": _deep_get(summary, "total_ms", "p99"),
        "output_tps": summary.get("output_tokens_per_s"),
        "req_tps": summary.get("requests_per_s"),
        "goodput": summary.get("goodput"),
        # 以下是新报告才有的字段；旧报告取不到就是 None。
        "goodput_all": summary.get("goodput_all"),
        "e2e_slo": summary.get("slo_e2e_ms"),
        "prefix_cache_hit_rate": metrics.get("prefix_cache_hit_rate"),
    }


def analyze_reports(reports: list[dict]) -> list[dict]:
    """把多份报告批量转成表格行。

    参数
    ----
    reports : list[dict]
        `load_report` 读出来的报告列表。

    返回
    ----
    list[dict]
        每份报告一行，按并发升序排列。
        为什么要排序：glob 的字典序会把 c10 排在 c2 前面，
        直接贴进文档会把"并发曲线"看成一团乱序。
    """
    # 列表推导式：[对每个元素做什么 for 元素 in 列表]。
    # 这里对每份报告调用 _analyze_one，得到等长的行列表。
    rows = [_analyze_one(report) for report in reports]

    # 并发缺失（旧报告/坏报告）时排到最后；0 是兜底值，避免 None 参与比较。
    rows.sort(key=lambda row: (row["concurrency"] is None, row["concurrency"] or 0))
    return rows


def _format_value(value: Any, kind: str) -> str:
    """按列类型格式化一个值；None 统一显示为 "-"。

    参数
    ----
    value : Any
        原始值，可能是 None、int、float 或 str。
    kind : str
        格式化方式：int / pct / num / raw，见 `_COLUMNS` 的注释。

    返回
    ----
    str
        可以直接放进 Markdown 单元格的文本。
    """
    if value is None:
        return "-"

    if kind == "pct":
        # .1% 把 0.832 渲染成 "83.2%"；成功率和命中率都是 0–1 的比例。
        return f"{value:.1%}"
    if kind == "int":
        return str(int(value))
    if kind == "num":
        return f"{value:.1f}"
    return str(value)


def render_markdown(rows: list[dict]) -> str:
    """把表格行渲染成 Markdown 文本。

    参数
    ----
    rows : list[dict]
        `analyze_reports` 的返回值。

    返回
    ----
    str
        包含表头、分隔线、数据行和末尾口径说明的 Markdown。

    失败行为
    --------
    不抛异常。rows 为空时也会输出表头，方便确认"glob 确实没匹配到文件"。
    """
    # 表头行：用 " | " 把每列标题连起来，两端补上竖线才是标准 Markdown 表格。
    header = "| " + " | ".join(title for _, title, _ in _COLUMNS) + " |"
    # 分隔行：Markdown 要求表头下面紧跟一行 ---。
    separator = "| " + " | ".join("---" for _ in _COLUMNS) + " |"

    lines = [header, separator]

    if not rows:
        # 没有数据时给一行占位，避免读者误以为渲染坏了。
        lines.append("| " + " | ".join("-" for _ in _COLUMNS) + " |")
    else:
        for row in rows:
            cells = [
                _format_value(row.get(key), kind) for key, _, kind in _COLUMNS
            ]
            lines.append("| " + " | ".join(cells) + " |")

    # 空行 + 引用块，说明每个数字的口径；缺了新报告时 goodput_all 会是 "-"。
    lines += [
        "",
        "> 口径说明：E2E 延迟使用 total_ms；goodput_all（端到端满足 SLO 的请求数）"
        "需要包含 e2e SLO 的新报告，旧报告显示为 \"-\"。",
    ]

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """命令行入口：展开 glob、读报告、打印/写出 Markdown。

    参数
    ----
    argv : list[str] | None
        参数列表；None 表示从 sys.argv 读取。测试传列表可避免起子进程。

    返回
    ----
    int
        进程退出码：0 表示分析完成；1 表示没有任何报告可分析。

    失败行为
    --------
    某个 glob 没有匹配到文件时只打印提示、继续处理其他 pattern；
    单个报告读取失败仍然抛异常（报告损坏必须让人知道）。
    """
    parser = argparse.ArgumentParser(
        description="把 M0 的 c*.json 压测报告汇总成一张 Markdown 表",
    )
    # nargs="+"：这个位置参数至少要给一个，给多个会收成列表。
    parser.add_argument("patterns", nargs="+", help="一个或多个 glob，例如 runs/m0/c*.json")
    parser.add_argument("--output", help="把 Markdown 写到这个路径；不填只打印")
    args = parser.parse_args(argv)

    paths: list[str] = []
    for pattern in args.patterns:
        matched = sorted(glob.glob(pattern))
        if not matched:
            print(f"警告：没有匹配到文件：{pattern}")
        paths.extend(matched)

    # dict.fromkeys 去重同时保留首次出现的顺序，
    # 防止两个 pattern 有重叠时同一份报告被统计两次。
    paths = list(dict.fromkeys(paths))

    if not paths:
        print("错误：没有任何报告可分析")
        return 1

    reports = [load_report(path) for path in paths]
    rows = analyze_reports(reports)
    markdown = render_markdown(rows)

    # 先打印到 stdout，方便直接看；再按需落盘。
    print(markdown)

    if args.output:
        # 写文件同样用 with，保证异常时也能关闭句柄。
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(markdown)

    return 0


if __name__ == "__main__":
    # 只有 `python -m hive.bench.analyze` 时才执行；被 import 时不会跑。
    raise SystemExit(main())
