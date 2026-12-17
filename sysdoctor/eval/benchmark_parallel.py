#!/usr/bin/env python3
"""正式测量多智能体串行/并行总时间，输出可复查摘要。"""

import argparse
import json
import os
import shlex
import statistics
import subprocess
import sys
from pathlib import Path

from verify_correctness import audit
from sysdoctor_core.trace2mermaid import render_file
from sysdoctor_core.trace2svg import render_file as render_svg_file
from sysdoctor_core.trace_compare_svg import render_file as render_compare_file

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
RUNNER = ROOT / "eval" / "run_end_to_end.py"


def repo_path(path: str | Path) -> str:
    """归档文件里写仓库相对路径，避免证据在不同机器间复制后仍暴露原始 home 路径。"""
    try:
        return str(Path(path).resolve().relative_to(REPO))
    except ValueError:
        return str(path)


def one_run(question: str, out_dir: Path, mode: str, parallel: int, index: int, timeout: float, required: set[str], replay: str, log_since: str) -> dict:
    """跑一次完整流程；用子进程隔离，避免线程/内核状态污染下一轮。"""
    stem = out_dir / f"{mode}{index}"
    trace_path = stem.with_suffix(".jsonl")
    # Bus 以追加模式写 trace；若 out-dir 被重复使用，上一轮事件会留在文件里，
    # 后续 trace.md 会把历史轮次重复画进来。每轮本来就是独立证据文件，先清掉同名旧文件。
    if trace_path.exists():
        trace_path.unlink()
    env = os.environ.copy()
    if replay:
        # client.py 在子进程 import 时读取 SYSPROBE_REPLAY；必须在 spawn 前显式注入，
        # 否则 benchmark.md 无法判断数字来自真实探针还是回放 fixture。
        env["SYSPROBE_REPLAY"] = replay
    cmd = [
        sys.executable,
        str(RUNNER),
        question,
        "--trace",
        str(trace_path),
        "--max-parallel",
        str(parallel),
        "--timeout",
        str(timeout),
        "--json",
    ]
    if log_since:
        cmd.extend(["--log-since", log_since])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30, check=False, env=env)
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError:
        result = {"status": "failed", "error": (proc.stderr or proc.stdout)[-500:], "metrics": {}}
    stem.with_suffix(".result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    metrics = result.get("metrics") or {}
    board_path = result.get("board_path", "")
    correct = False
    if board_path and Path(board_path).exists():
        board = json.loads(Path(board_path).read_text(encoding="utf-8"))
        correct = all(ok for ok, _ in audit(board, required))

    trace_md = ""
    trace_svg = ""
    if result.get("trace") and Path(result["trace"]).exists():
        # 读证据的人最需要直接“看见并行波次”。Mermaid 适合源码阅读，
        # SVG 适合打包/演示；二者都由同一份 trace 生成，不手画第二份事实。
        trace_md = str(stem) + ".trace.md"
        trace_svg = str(stem) + ".trace.svg"
        try:
            render_file(result["trace"], trace_md, title=f"{mode.capitalize()} run {index} task timeline")
        except Exception:
            trace_md = ""
        try:
            render_svg_file(result["trace"], trace_svg, title=f"{mode.capitalize()} run {index} execution timeline")
        except Exception:
            trace_svg = ""

    return {
        "mode": mode,
        "index": index,
        "status": result.get("status", "failed"),
        "correct": correct,
        "duration_ms": metrics.get("duration_ms", 0.0),
        "peak_parallel": metrics.get("peak_parallel", 0),
        # 下面这些结构指标和耗时来自同一份 trace。放进每行结果后，
        # benchmark 自身就能证明协作形态，不必让读者再手动跑第二个检查脚本。
        "agent_type_count": metrics.get("agent_type_count", 0),
        "interaction_pair_count": metrics.get("interaction_pair_count", 0),
        "dependency_violation_count": metrics.get("dependency_violation_count", 0),
        "assignment_count": metrics.get("assignment_count", 0),
        "trace": repo_path(result.get("trace", "")) if result.get("trace") else "",
        "trace_md": repo_path(trace_md) if trace_md else "",
        "trace_svg": repo_path(trace_svg) if trace_svg else "",
        "board_path": repo_path(board_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="SysDoctor 串行/并行正式计时")
    parser.add_argument("question", help="同一个复杂故障问题；两轮输入必须一致")
    parser.add_argument("--repeat", type=int, default=3, help="每种模式重复次数，默认 3")
    parser.add_argument("--out-dir", default="runs/sysdoctor-bench", help="trace/board/summary 输出目录")
    parser.add_argument("--timeout", type=float, default=180.0, help="单轮消息超时秒数")
    parser.add_argument("--expect", action="append", default=[], help="正确性必须覆盖的 finding 引用，可重复传入")
    parser.add_argument("--log-since", default="", help="日志采集窗口，如 10m/2h；默认沿用 sysprobe")
    parser.add_argument(
        "--replay",
        default=os.environ.get("SYSPROBE_REPLAY", ""),
        help="sysprobe replay fixture 目录；留空表示实时采集。该值会写入摘要，防止证据口径不明",
    )
    args = parser.parse_args()

    replay = str(Path(args.replay).resolve()) if args.replay else ""
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for index in range(1, args.repeat + 1):
        # 串行/并行交替跑，降低 prefix cache 变热、GPU 噪声偏向某一组的系统性影响。
        for mode, parallel in (("serial", 1), ("parallel", 4)):
            rows.append(one_run(args.question, out_dir, mode, parallel, index, args.timeout, set(args.expect), replay, args.log_since))
            print(f"{mode}{index}: {rows[-1]['status']} {rows[-1]['duration_ms'] / 1000:.2f}s")

    grouped = {
        mode: [row["duration_ms"] for row in rows if row["mode"] == mode and row["status"] == "ok"]
        for mode in ("serial", "parallel")
    }
    correct_count = sum(1 for row in rows if row["correct"])
    command_parts = [
        shlex.quote(args.question),
        "--repeat", str(args.repeat),
        "--out-dir", shlex.quote(str(args.out_dir)),
        "--timeout", str(args.timeout),
    ]
    if args.log_since:
        command_parts += ["--log-since", shlex.quote(args.log_since)]
    if replay:
        command_parts += ["--replay", shlex.quote(repo_path(replay))]
    for expected in args.expect:
        command_parts += ["--expect", shlex.quote(expected)]
    command = "uv run python sysdoctor/eval/benchmark_parallel.py " + " ".join(command_parts)
    summary = {
        "question": args.question,
        "command": command,
        "evidence_mode": "replay" if replay else "live",
        "replay": repo_path(replay) if replay else "",
        "log_since": args.log_since,
        "runs": rows,
        "ok": {key: len(value) for key, value in grouped.items()},
        "correct_runs": correct_count,
        "correct_rate": correct_count / len(rows) if rows else 0,
    }
    structural = [row for row in rows if row["status"] == "ok" and row["trace"]]
    if structural:
        # 结构指标理论上各轮一致；取最小交互/分配数和最大违例数，
        # 让摘要反映最差一轮，而不是被最好的一轮抬高。
        summary["collaboration"] = {
            "agent_type_count": min(row["agent_type_count"] for row in structural),
            "interaction_pair_count": min(row["interaction_pair_count"] for row in structural),
            "assignment_count": min(row["assignment_count"] for row in structural),
            "dependency_violation_count": max(row["dependency_violation_count"] for row in structural),
        }

    if all(grouped.values()):
        serial = statistics.mean(grouped["serial"])
        parallel = statistics.mean(grouped["parallel"])
        reduction = (serial - parallel) / serial * 100
        summary.update(
            {
                "serial_mean_ms": serial,
                "parallel_mean_ms": parallel,
                "speedup": serial / parallel,
                "time_reduction_pct": reduction,
                "meets_20pct": reduction >= 20,
            }
        )

    # 单独看一条并行 trace 只能证明“发生了重叠”，把串/并行放到同一坐标轴才能
    # 直观看出节省时间来自哪里。图仍由 trace 机械生成，不手工补画。
    if "speedup" in summary:
        serial_trace = next((row for row in rows if row["mode"] == "serial" and row["trace"]), None)
        parallel_trace = next((row for row in rows if row["mode"] == "parallel" and row["trace"]), None)
        if serial_trace and parallel_trace:
            compare_path = out_dir / "serial-vs-parallel.svg"
            try:
                render_compare_file(
                    REPO / serial_trace["trace"],
                    REPO / parallel_trace["trace"],
                    compare_path,
                    subtitle=(
                        "DAG task intervals from the same fixed Linux evidence replay"
                        if replay else
                        "DAG task intervals from live sysprobe evidence"
                    ),
                    summary=(
                        f"Mean over {args.repeat} paired runs: serial {serial / 1000:.2f} s · "
                        f"parallel {parallel / 1000:.2f} s · speedup {summary['speedup']:.2f}× · "
                        f"time reduction {summary['time_reduction_pct']:.1f}%"
                    ),
                )
                summary["comparison_svg"] = repo_path(compare_path)
            except Exception:
                pass

    (out_dir / "benchmark.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# SysDoctor 串行/并行测量",
        "",
        f"- 问题：{args.question}",
        f"- 证据模式：{summary['evidence_mode']}" + (f"（`{repo_path(replay)}`）" if replay else "（实时探针）") + (f"，日志窗口 `{args.log_since}`" if args.log_since else ""),
        f"- 成功轮次：serial {summary['ok']['serial']}/{args.repeat}，parallel {summary['ok']['parallel']}/{args.repeat}",
        f"- 正确轮次：{correct_count}/{len(rows)}（正确率 {summary['correct_rate']:.0%}）",
    ]
    if summary.get("collaboration"):
        collab = summary["collaboration"]
        lines.append(
            "- 协作结构："
            f"{collab['agent_type_count']} 类智能体，"
            f"{collab['interaction_pair_count']} 对双向交互，"
            f"{collab['assignment_count']} 条自动分配，"
            f"依赖违例 {collab['dependency_violation_count']}"
        )
    if "speedup" in summary:
        lines += [
            f"- serial 平均：{summary['serial_mean_ms'] / 1000:.2f}s",
            f"- parallel 平均：{summary['parallel_mean_ms'] / 1000:.2f}s",
            f"- 加速比：{summary['speedup']:.2f}x",
            f"- 总时间减少：{summary['time_reduction_pct']:.1f}%",
        ]
        if summary.get("comparison_svg"):
            lines.append(f"- 对比图：`{summary['comparison_svg']}`")
    lines += ["", "| mode | run | status | correct | duration_s | peak_parallel | trace | visualization | svg |", "|---|---:|---|---|---:|---:|---|---|---|"]
    lines += [
        f"| {row['mode']} | {row['index']} | {row['status']} | {row['correct']} | {row['duration_ms'] / 1000:.2f} | {row['peak_parallel']} | `{row['trace']}` | `{row.get('trace_md', '')}` | `{row.get('trace_svg', '')}` |"
        for row in rows
    ]
    lines += ["", "## 复现命令", "", "```bash", command, "```"]
    (out_dir / "benchmark.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(json.dumps({key: value for key, value in summary.items() if key != "runs"}, ensure_ascii=False, indent=2))
    return 0 if summary.get("meets_20pct") else 1


if __name__ == "__main__":
    raise SystemExit(main())
