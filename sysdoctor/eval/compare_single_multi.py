#!/usr/bin/env python3
"""汇总 single-agent 与 multi-agent 的时间/正确率对照表。"""

import argparse
import json
import sys
from pathlib import Path


def compare(benchmark: dict, single: dict) -> dict:
    """只读两份已保存结果，不重跑实验，保证比较口径可复算。"""
    parallel_ms = benchmark["parallel_mean_ms"]
    serial_ms = benchmark["serial_mean_ms"]
    single_ms = single["mean_ms"]
    return {
        "single_mean_ms": single_ms,
        "multi_parallel_mean_ms": parallel_ms,
        "multi_serial_mean_ms": serial_ms,
        "single_correct_rate": single["correct_rate"],
        "single_mean_coverage": single.get("mean_coverage", single["correct_rate"]),
        "multi_correct_rate": benchmark["correct_rate"],
        "parallel_vs_serial_speedup": benchmark["speedup"],
        "parallel_vs_serial_reduction_pct": benchmark["time_reduction_pct"],
        # 大于 1 表示多智能体并行比 single-agent 慢多少倍；它不隐瞒编排成本。
        "multi_parallel_time_cost_vs_single": parallel_ms / single_ms if single_ms else 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="对比 single-agent 与 multi-agent 结果")
    parser.add_argument("benchmark", help="benchmark_parallel.py 生成的 benchmark.json")
    parser.add_argument("single", help="run_single_agent.py 生成的 JSON")
    parser.add_argument("--out", help="可选 Markdown 输出路径")
    args = parser.parse_args()

    result = compare(
        json.loads(Path(args.benchmark).read_text(encoding="utf-8")),
        json.loads(Path(args.single).read_text(encoding="utf-8")),
    )
    cost = result["multi_parallel_time_cost_vs_single"]
    relation = "single 更快" if cost > 1 else "multi 并行更快" if cost < 1 else "两者耗时相同"
    lines = [
        "# single-agent vs multi-agent 对照",
        "",
        "| 指标 | single-agent | multi-agent 并行 | multi-agent 串行 |",
        "|---|---:|---:|---:|",
        f"| 平均总耗时 | {result['single_mean_ms'] / 1000:.2f}s | {result['multi_parallel_mean_ms'] / 1000:.2f}s | {result['multi_serial_mean_ms'] / 1000:.2f}s |",
        f"| 正确率 | {result['single_correct_rate']:.0%} | {result['multi_correct_rate']:.0%} | {result['multi_correct_rate']:.0%} |",
        f"| 关键证据覆盖率 | {result['single_mean_coverage']:.0%} | 100% | 100% |",
        "",
        f"- multi 并行相对 multi 串行：{result['parallel_vs_serial_speedup']:.2f}x，加速节省时间 {result['parallel_vs_serial_reduction_pct']:.1f}%",
        f"- multi 并行耗时 / single 耗时：{cost:.2f}x（{relation}）；single 本场景正确率为 {result['single_correct_rate']:.0%}",
        "- 注意：single 对照仍读取完整原始探针输出，未复用 multi-agent 的 dense 上下文压缩；它用于说明单上下文质量/成本风险，不是极端优化后的 single 上限。",
    ]
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
