#!/usr/bin/env python3
"""正式测量多智能体串行/并行总时间，写入完整实验溯源信息并输出可复查摘要。"""

import argparse
from datetime import datetime, timezone
import json
import math
import os
import shlex
import statistics
import subprocess
import sys
from pathlib import Path

from verify_correctness import audit, audit_warnings
from sysdoctor_core.trace2mermaid import render_file
from sysdoctor_core.trace2svg import render_file as render_svg_file
from sysdoctor_core.trace_compare_svg import render_file as render_compare_file
from sysdoctor_core.trace_eval import load_trace, select_run

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
RUNNER = ROOT / "eval" / "run_end_to_end.py"


def repo_path(path: str | Path) -> str:
    """归档文件里写仓库相对路径，避免证据在不同机器间复制后仍暴露原始 home 路径。"""
    try:
        return str(Path(path).resolve().relative_to(REPO))
    except ValueError:
        return str(path)


def _run_probe_cmd(cmd: list[str], timeout: float = 5.0) -> str:
    """安全采集环境元数据命令输出；失败时返回空串，绝不编造环境字段。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _percentile(values: list[float], pct: float) -> float:
    """线性插值分位数（pct in [0, 100]）；空列表返回 0.0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _extract_trace_provenance(trace_path: Path) -> dict:
    """从单轮 trace 提取各阶段执行模式与真实/估算 token 统计。"""
    stage_modes: dict[str, str] = {}
    prompt_tokens_real = 0
    completion_tokens_real = 0
    cached_tokens_real = 0
    saw_real_tokens = False
    prompt_tokens_est = 0
    completion_tokens_est = 0
    llm_calls = 0

    try:
        events = select_run(load_trace(str(trace_path)))
    except (OSError, ValueError):
        return {
            "stage_modes": stage_modes,
            "llm_calls": 0,
            "tokens_real": None,
            "tokens_est": {"prompt": 0, "completion": 0},
        }

    for ev in events:
        kind = ev.get("ev")
        if kind in {"plan_mode", "diag_mode", "review_mode"} and ev.get("mode"):
            stage_modes[kind] = str(ev["mode"])
        elif kind == "llm_call_end":
            llm_calls += 1
            prompt_tokens_est += int(ev.get("prompt_tokens_est") or 0)
            completion_tokens_est += int(ev.get("completion_tokens_est") or 0)
            usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            pt = ev.get("prompt_tokens", usage.get("prompt_tokens"))
            ct = ev.get("completion_tokens", usage.get("completion_tokens"))
            cached = ev.get("cached_tokens")
            if cached is None and isinstance(usage.get("prompt_tokens_details"), dict):
                cached = usage["prompt_tokens_details"].get("cached_tokens")
            if pt is not None or ct is not None:
                saw_real_tokens = True
                prompt_tokens_real += int(pt or 0)
                completion_tokens_real += int(ct or 0)
                cached_tokens_real += int(cached or 0)

    return {
        "stage_modes": stage_modes,
        "llm_calls": llm_calls,
        "tokens_real": (
            {
                "prompt": prompt_tokens_real,
                "completion": completion_tokens_real,
                "cached": cached_tokens_real,
            }
            if saw_real_tokens
            else None
        ),
        "tokens_est": {
            "prompt": prompt_tokens_est,
            "completion": completion_tokens_est,
        },
    }


def collect_provenance(args: argparse.Namespace) -> dict:
    """采集实验溯源头信息（git/模型/GPU/关键环境变量），保证 benchmark.json 可复查。"""
    git_sha = _run_probe_cmd(["git", "-C", str(REPO), "rev-parse", "HEAD"])
    dirty_out = _run_probe_cmd(["git", "-C", str(REPO), "status", "--porcelain"])
    gpu = _run_probe_cmd(
        ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"]
    )
    vllm_version = args.vllm_version or os.environ.get("VLLM_VERSION", "")
    if not vllm_version:
        vllm_version = _run_probe_cmd(
            [sys.executable, "-c", "import vllm; print(vllm.__version__)"],
            timeout=5.0,
        )
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "git_sha": git_sha or "unknown",
        "dirty": bool(dirty_out) if git_sha else None,
        "model": args.model or os.environ.get("LLM_MODEL", "") or "unknown",
        "gpu": gpu or "none/unknown",
        "vllm_version": vllm_version or "unknown",
        "SD_NO_THINK": os.environ.get("SD_NO_THINK", "1"),
        "SD_PLANNER_LLM": os.environ.get("SD_PLANNER_LLM", "0"),
        "SD_STRICT_JSON": os.environ.get("SD_STRICT_JSON", "0"),
        "SD_DIAG_SC": os.environ.get("SD_DIAG_SC", "0"),
        "prefix_cache": args.prefix_cache or os.environ.get("SD_PREFIX_CACHE", "unknown"),
        "warmup_runs": args.warmup,
    }


def _stats_block(values: list[float]) -> dict:
    """输出均值、中位数、标准差、极值与 P95（毫秒）。"""
    if not values:
        return {}
    return {
        "mean_ms": statistics.mean(values),
        "median_ms": statistics.median(values),
        "std_ms": statistics.stdev(values) if len(values) >= 2 else 0.0,
        "min_ms": min(values),
        "max_ms": max(values),
        "p95_ms": _percentile(values, 95.0),
    }


def _clean_stale_outputs(stem: Path) -> None:
    """运行前清除同名旧产物，防止失败轮次误读上一轮的 board/result/可视化。"""
    for suffix in (".jsonl", ".board.json", ".result.json", ".trace.md", ".trace.svg"):
        path = Path(f"{stem}{suffix}")
        if path.exists():
            path.unlink()


def one_run(
    question: str,
    out_dir: Path,
    mode: str,
    parallel: int,
    index: int,
    timeout: float,
    required: set[str],
    replay: str,
    log_since: str,
    *,
    allow_partial: bool = False,
    strict_precision: bool = False,
) -> dict:
    """跑一次完整流程；用子进程隔离，避免线程/内核状态污染下一轮。"""
    stem = out_dir / f"{mode}{index}"
    trace_path = stem.with_suffix(".jsonl")
    _clean_stale_outputs(stem)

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
    warnings: list[str] = []
    if board_path and Path(board_path).exists():
        board = json.loads(Path(board_path).read_text(encoding="utf-8"))
        correct = all(
            ok
            for ok, _ in audit(
                board,
                required,
                allow_partial=allow_partial,
                strict_precision=strict_precision,
            )
        )
        warnings = audit_warnings(board, required)

    trace_md = ""
    trace_svg = ""
    viz_errors: list[str] = []
    trace_prov = {"stage_modes": {}, "llm_calls": 0, "tokens_real": None, "tokens_est": {"prompt": 0, "completion": 0}}
    if result.get("trace") and Path(result["trace"]).exists():
        trace_prov = _extract_trace_provenance(Path(result["trace"]))
        # 读证据的人最需要直接“看见并行波次”。Mermaid 适合源码阅读，
        # SVG 适合打包/演示；二者都由同一份 trace 生成，不手画第二份事实。
        candidate_md = f"{stem}.trace.md"
        candidate_svg = f"{stem}.trace.svg"
        try:
            render_file(result["trace"], candidate_md, title=f"{mode.capitalize()} run {index} task timeline")
            trace_md = candidate_md
        except Exception as exc:
            err = f"trace_md render failed ({mode}{index}): {exc}"
            viz_errors.append(err)
            print(f"[WARN] {err}", file=sys.stderr)
        try:
            render_svg_file(result["trace"], candidate_svg, title=f"{mode.capitalize()} run {index} execution timeline")
            trace_svg = candidate_svg
        except Exception as exc:
            err = f"trace_svg render failed ({mode}{index}): {exc}"
            viz_errors.append(err)
            print(f"[WARN] {err}", file=sys.stderr)

    return {
        "mode": mode,
        "index": index,
        "status": result.get("status", "failed"),
        "correct": correct,
        "audit_warnings": warnings,
        "duration_ms": metrics.get("duration_ms", 0.0),
        "peak_parallel": metrics.get("peak_parallel", 0),
        # 下面这些结构指标和耗时来自同一份 trace。放进每行结果后，
        # benchmark 自身就能证明协作形态，不必让读者再手动跑第二个检查脚本。
        "agent_type_count": metrics.get("agent_type_count", 0),
        "interaction_pair_count": metrics.get("interaction_pair_count", 0),
        "dependency_violation_count": metrics.get("dependency_violation_count", 0),
        "assignment_count": metrics.get("assignment_count", 0),
        "control_msgs": metrics.get("control_msgs", 0),
        "semantic_msgs": metrics.get("semantic_msgs", 0),
        "stage_modes": trace_prov["stage_modes"],
        "llm_calls": trace_prov["llm_calls"],
        "tokens_real": trace_prov["tokens_real"],
        "tokens_est": trace_prov["tokens_est"],
        "viz_errors": viz_errors,
        "trace": repo_path(result.get("trace", "")) if result.get("trace") else "",
        "trace_md": repo_path(trace_md) if trace_md else "",
        "trace_svg": repo_path(trace_svg) if trace_svg else "",
        "board_path": repo_path(board_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="SysDoctor 串行/并行正式计时")
    parser.add_argument("question", help="同一个复杂故障问题；两轮输入必须一致")
    parser.add_argument("--repeat", type=int, default=3, help="每种模式重复次数，默认 3")
    parser.add_argument("--warmup", type=int, default=1, help="正式计时前每种模式的预热轮数，默认 1")
    parser.add_argument("--out-dir", default="runs/sysdoctor-bench", help="trace/board/summary 输出目录")
    parser.add_argument("--timeout", type=float, default=180.0, help="单轮消息超时秒数")
    parser.add_argument("--expect", action="append", default=[], help="正确性必须覆盖的 finding 引用，可重复传入")
    parser.add_argument("--log-since", default="", help="日志采集窗口，如 10m/2h；默认沿用 sysprobe")
    parser.add_argument("--model", default="", help="写入溯源头的模型名（默认读 LLM_MODEL）")
    parser.add_argument("--vllm-version", default="", help="写入溯源头的 vLLM 版本（默认自动探测）")
    parser.add_argument("--prefix-cache", default="", help="prefix caching 状态说明（如 enabled/disabled/unknown）")
    parser.add_argument("--allow-partial", action="store_true", help="允许 partial=True 报告通过审计")
    parser.add_argument("--strict-precision", action="store_true", help="将无关/多余根因升级为审计失败")
    parser.add_argument(
        "--replay",
        default=os.environ.get("SYSPROBE_REPLAY", ""),
        help="sysprobe replay fixture 目录；留空表示实时采集。该值会写入摘要，防止证据口径不明",
    )
    args = parser.parse_args()

    replay = str(Path(args.replay).resolve()) if args.replay else ""
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    compare_path = out_dir / "serial-vs-parallel.svg"
    if compare_path.exists():
        compare_path.unlink()

    provenance = collect_provenance(args)

    # 预热轮次放在独立目录，避免混入正式统计和图表证据。
    if args.warmup > 0:
        warmup_dir = out_dir / "_warmup"
        warmup_dir.mkdir(parents=True, exist_ok=True)
        for index in range(1, args.warmup + 1):
            for mode, parallel in (("serial", 1), ("parallel", 4)):
                w_row = one_run(
                    args.question,
                    warmup_dir,
                    mode,
                    parallel,
                    index,
                    args.timeout,
                    set(args.expect),
                    replay,
                    args.log_since,
                    allow_partial=args.allow_partial,
                    strict_precision=args.strict_precision,
                )
                print(f"warmup-{mode}{index}: {w_row['status']} {w_row['duration_ms'] / 1000:.2f}s")

    rows = []
    for index in range(1, args.repeat + 1):
        # 串行/并行交替跑，降低 prefix cache 变热、GPU 噪声偏向某一组的系统性影响。
        for mode, parallel in (("serial", 1), ("parallel", 4)):
            rows.append(
                one_run(
                    args.question,
                    out_dir,
                    mode,
                    parallel,
                    index,
                    args.timeout,
                    set(args.expect),
                    replay,
                    args.log_since,
                    allow_partial=args.allow_partial,
                    strict_precision=args.strict_precision,
                )
            )
            print(f"{mode}{index}: {rows[-1]['status']} {rows[-1]['duration_ms'] / 1000:.2f}s")

    grouped = {
        mode: [row["duration_ms"] for row in rows if row["mode"] == mode and row["status"] == "ok"]
        for mode in ("serial", "parallel")
    }
    all_runs_ok = (
        len(grouped["serial"]) == args.repeat
        and len(grouped["parallel"]) == args.repeat
        and all(row["status"] == "ok" for row in rows)
    )
    correct_count = sum(1 for row in rows if row["correct"])
    correct_rate = correct_count / len(rows) if rows else 0.0

    # 聚合每阶段执行模式与 token 统计（仅在 trace 含真实 usage 时给出 tokens_real）。
    stage_modes_agg: dict[str, list[str]] = {}
    for row in rows:
        for stage, val in (row.get("stage_modes") or {}).items():
            seen = stage_modes_agg.setdefault(stage, [])
            if val not in seen:
                seen.append(val)
    real_rows = [row["tokens_real"] for row in rows if row.get("tokens_real") is not None]
    provenance["stage_modes"] = {k: (v[0] if len(v) == 1 else v) for k, v in stage_modes_agg.items()}
    provenance["tokens_real_total"] = (
        {
            "prompt": sum(item["prompt"] for item in real_rows),
            "completion": sum(item["completion"] for item in real_rows),
            "cached": sum(item["cached"] for item in real_rows),
        }
        if real_rows
        else None
    )
    provenance["tokens_est_total"] = {
        "prompt": sum((row.get("tokens_est") or {}).get("prompt", 0) for row in rows),
        "completion": sum((row.get("tokens_est") or {}).get("completion", 0) for row in rows),
    }

    command_parts = [
        shlex.quote(args.question),
        "--repeat", str(args.repeat),
        "--warmup", str(args.warmup),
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

    viz_errors = [err for row in rows for err in (row.get("viz_errors") or [])]
    summary = {
        "provenance": provenance,
        "question": args.question,
        "command": command,
        "evidence_mode": "replay" if replay else "live",
        "replay": repo_path(replay) if replay else "",
        "log_since": args.log_since,
        "runs": rows,
        "ok": {key: len(value) for key, value in grouped.items()},
        "all_runs_ok": all_runs_ok,
        "correct_runs": correct_count,
        "correct_rate": correct_rate,
        "viz_errors": viz_errors,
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
            "control_msgs": min(row.get("control_msgs", 0) for row in structural),
            "semantic_msgs": min(row.get("semantic_msgs", 0) for row in structural),
        }

    # 配对加速比：只统计同序号串/并行都成功的轮次，降低时间漂移干扰。
    by_idx = {}
    for row in rows:
        if row["status"] == "ok" and row["duration_ms"] > 0:
            by_idx.setdefault(row["index"], {})[row["mode"]] = row["duration_ms"]
    paired_speedups = [
        pair["serial"] / pair["parallel"]
        for _, pair in sorted(by_idx.items())
        if "serial" in pair and "parallel" in pair
    ]

    if all(grouped.values()):
        serial = statistics.mean(grouped["serial"])
        parallel = statistics.mean(grouped["parallel"])
        reduction = (serial - parallel) / serial * 100
        serial_stats = _stats_block(grouped["serial"])
        parallel_stats = _stats_block(grouped["parallel"])
        summary.update(
            {
                "serial_mean_ms": serial,
                "parallel_mean_ms": parallel,
                "serial_stats": serial_stats,
                "parallel_stats": parallel_stats,
                "speedup": serial / parallel,
                "paired_speedups": paired_speedups,
                "paired_speedup_mean": statistics.mean(paired_speedups) if paired_speedups else 0.0,
                "paired_speedup_median": statistics.median(paired_speedups) if paired_speedups else 0.0,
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
                        f"Mean over {args.repeat} paired runs: serial {summary['serial_mean_ms'] / 1000:.2f} s · "
                        f"parallel {summary['parallel_mean_ms'] / 1000:.2f} s · speedup {summary['speedup']:.2f}× · "
                        f"time reduction {summary['time_reduction_pct']:.1f}%"
                    ),
                )
                summary["comparison_svg"] = repo_path(compare_path)
            except Exception as exc:
                err = f"comparison_svg render failed: {exc}"
                viz_errors.append(err)
                summary["viz_errors"] = viz_errors
                print(f"[WARN] {err}", file=sys.stderr)

    (out_dir / "benchmark.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# SysDoctor 串行/并行测量",
        "",
        f"- 时间（UTC）：`{provenance['timestamp_utc']}`",
        f"- 版本：`{provenance['git_sha']}`（dirty={provenance['dirty']}），模型：`{provenance['model']}`，GPU：`{provenance['gpu']}`，vLLM：`{provenance['vllm_version']}`",
        f"- 环境变量：`SD_NO_THINK={provenance['SD_NO_THINK']}`，`SD_PLANNER_LLM={provenance['SD_PLANNER_LLM']}`，`SD_STRICT_JSON={provenance['SD_STRICT_JSON']}`，`SD_DIAG_SC={provenance['SD_DIAG_SC']}`，prefix_cache=`{provenance['prefix_cache']}`",
        f"- 问题：{args.question}",
        f"- 证据模式：{summary['evidence_mode']}" + (f"（`{repo_path(replay)}`）" if replay else "（实时探针）") + (f"，日志窗口 `{args.log_since}`" if args.log_since else ""),
        f"- 预热轮数：每种模式 {args.warmup} 轮",
        f"- 成功轮次：serial {summary['ok']['serial']}/{args.repeat}，parallel {summary['ok']['parallel']}/{args.repeat}",
        f"- 正确轮次：{correct_count}/{len(rows)}（正确率 {correct_rate:.0%}）",
    ]
    if provenance.get("stage_modes"):
        lines.append(f"- 各阶段模式：`{json.dumps(provenance['stage_modes'], ensure_ascii=False)}`")
    if provenance.get("tokens_real_total") is not None:
        lines.append(f"- 真实 Token 总计：`{provenance['tokens_real_total']}`")
    if summary.get("collaboration"):
        collab = summary["collaboration"]
        lines.append(
            "- 协作结构："
            f"{collab['agent_type_count']} 类智能体，"
            f"{collab['interaction_pair_count']} 对双向交互，"
            f"{collab['assignment_count']} 条自动分配，"
            f"控制消息 {collab['control_msgs']} / 语义消息 {collab['semantic_msgs']}，"
            f"依赖违例 {collab['dependency_violation_count']}"
        )
    if "speedup" in summary:
        ss = summary["serial_stats"]
        ps = summary["parallel_stats"]
        lines += [
            f"- serial：平均 {ss['mean_ms'] / 1000:.2f}s，中位数 {ss['median_ms'] / 1000:.2f}s，std {ss['std_ms'] / 1000:.3f}s，min/max {ss['min_ms'] / 1000:.2f}s/{ss['max_ms'] / 1000:.2f}s，P95 {ss['p95_ms'] / 1000:.2f}s",
            f"- parallel：平均 {ps['mean_ms'] / 1000:.2f}s，中位数 {ps['median_ms'] / 1000:.2f}s，std {ps['std_ms'] / 1000:.3f}s，min/max {ps['min_ms'] / 1000:.2f}s/{ps['max_ms'] / 1000:.2f}s，P95 {ps['p95_ms'] / 1000:.2f}s",
            f"- 加速比：{summary['speedup']:.2f}x（配对均值 {summary['paired_speedup_mean']:.2f}x，配对中位数 {summary['paired_speedup_median']:.2f}x）",
            f"- 总时间减少：{summary['time_reduction_pct']:.1f}%",
        ]
        if summary.get("comparison_svg"):
            lines.append(f"- 对比图：`{summary['comparison_svg']}`")
    if viz_errors:
        lines.append(f"- 可视化告警：{len(viz_errors)} 条（详见 benchmark.json 的 `viz_errors`）")
    lines += ["", "| mode | run | status | correct | duration_s | peak_parallel | trace | visualization | svg |", "|---|---:|---|---|---:|---:|---|---|---|"]
    lines += [
        f"| {row['mode']} | {row['index']} | {row['status']} | {row['correct']} | {row['duration_ms'] / 1000:.2f} | {row['peak_parallel']} | `{row['trace']}` | `{row.get('trace_md', '')}` | `{row.get('trace_svg', '')}` |"
        for row in rows
    ]
    lines += ["", "## 复现命令", "", "```bash", command, "```"]
    (out_dir / "benchmark.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(json.dumps({key: value for key, value in summary.items() if key != "runs"}, ensure_ascii=False, indent=2))
    passed = bool(summary.get("meets_20pct")) and correct_rate == 1.0 and all_runs_ok
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
