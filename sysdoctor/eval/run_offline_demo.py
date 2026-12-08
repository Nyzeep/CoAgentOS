#!/usr/bin/env python3
"""离线演示入口：不依赖 GPU / AIOS 内核，跑完整 8 角色链路并自检。

用途
----
1. 新机器 clone 下来没有 GPU，也能生成一份可检查的 trace/report；
2. CI 里没有模型，也能验证“并行、双向交互、依赖顺序、报告”没有回归；
3. 答辩前先用它确认检查脚本本身是 PASS，再上真机跑真实模型。

怎么做到离线
------------
- 探针：`SYSPROBE_REPLAY` 指向 `sysdoctor/tests/fixtures/sysprobe/`，读回放 JSON；
- 模型：把 `chat_json` 换成返回固定对象的假函数，只验证链路和证据规则；
- 报告：Reporter 本来就是确定性模板，不需要模型。

注意
----
这里的数字只能证明“流程正确”，不能写进性能答辩材料。
真实 TTFT/TPOT/吞吐必须用 `hive/bench/loadgen.py` 在 GPU 上测。
"""

import argparse
import json
import sys
from pathlib import Path

# 把 sysdoctor/ 放进搜索路径：脚本在 eval/ 下，`sysdoctor_core`、`agents`、`tools`
# 都在上一级；直接 `python sysdoctor/eval/run_offline_demo.py` 时默认找不到它们。
SYSDOCTOR_ROOT = Path(__file__).resolve().parents[1]
if str(SYSDOCTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(SYSDOCTOR_ROOT))

import agents.diagnoser.entry as diagnoser_entry          # noqa: E402
import agents.planner.entry as planner_entry              # noqa: E402
from sysdoctor_core import base                           # noqa: E402
from sysdoctor_core.orchestrator import run_sysdoctor     # noqa: E402
from sysdoctor_core.schemas import (                      # noqa: E402
    CompactDiagnosis,
    CompactRootCause,
    Plan,
    Review,
    SeverityReport,
    Subtask,
)
from sysdoctor_core.trace2mermaid import render_file      # noqa: E402
from sysdoctor_core.trace_eval import (                   # noqa: E402
    analyze_trace,
    check_requirements,
    load_trace,
)
from eval.verify_correctness import audit                 # noqa: E402
from tools.sysprobe import client                         # noqa: E402

FIXTURES = SYSDOCTOR_ROOT / "tests" / "fixtures" / "sysprobe"

# 每个 Analyst 的 anomalies 数量（与 fixtures 一致）。
# 假模型必须返回等长的 severities：真实契约要求“一条异常一个等级”，
# 长度不一致会被 Analyst 判为结构错误并重试。
SEVERITY_COUNTS = {
    "resource_analyst": 2,
    "storage_analyst": 2,
    "network_analyst": 1,
    "log_analyst": 1,
}


def fake_chat_json(agent, system, user, model_cls, **kwargs):
    """按 schema 返回固定对象，替代真实模型。

    参数
    ----
    agent : str
        调用方名字，用来区分四个 Analyst 的 severity 数量。
    model_cls : type
        期望的 pydantic 模型类；本函数只认识链路里实际用到的四种。
    其余参数 : 忽略
        真实的 system/user 内容不影响离线链路验证。

    返回
    ----
    pydantic 模型实例
        直接通过 `chat_json` 的校验，模拟“模型一次输出就合法”。

    失败行为
    --------
    遇到未准备的 schema 抛 TypeError：说明链路新增了模型调用，
    这个假模型需要同步扩展，不能静默返回错误类型。
    """
    _ = system, user, kwargs

    if model_cls is Plan:
        # 默认 SD_PLANNER_LLM=0 不会走到这里；打开开关时用它验证模型规划路径。
        return Plan(
            subtasks=[
                Subtask(id=f"t_{cap}", capability=cap, focus="离线演示", depends_on=[])
                for cap in ("cpu_mem", "disk", "network", "log")
            ]
        )

    if model_cls is SeverityReport:
        return SeverityReport(severities=["high"] * SEVERITY_COUNTS[agent])

    if model_cls is CompactDiagnosis:
        # 四个领域各引用一条 finding，保证跨域关联检查能通过。
        return CompactDiagnosis(
            rc=[
                CompactRootCause(
                    s="demo-svc 写日志失败并伴随磁盘与连接压力",
                    f=["t_resource#1", "t_disk#0", "t_network#0", "t_log#0"],
                    c=0.8,
                )
            ]
        )

    if model_cls is Review:
        return Review(verdict="approve", issues=[])

    raise TypeError(f"离线假模型没有准备 {model_cls!r}")


def run(out_dir: Path, question: str, max_parallel: int, timeout: float) -> int:
    """跑一次完整链路并执行赛题检查，返回进程退出码。

    参数
    ----
    out_dir : Path
        输出目录；会写入 trace.jsonl / report.md / board.json / trace.md。
    question : str
        用户故障描述，直接传给 Planner。
    max_parallel : int
        DAG 最大并发；离线演示用 4 验证并行。
    timeout : float
        单步消息等待上限；假模型很快，10s 足够。

    返回
    ----
    int
        0 表示运行成功且赛题检查、正确性审计全部 PASS；1 表示有失败。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / "trace.jsonl"
    # Bus 用追加模式；重复演示时旧事件会混进来，先清掉本次要写的 trace。
    if trace_path.exists():
        trace_path.unlink()

    # 保存并替换模型入口；用 try/finally 恢复，方便以后从其他脚本调用 run()。
    originals = {
        base: base.chat_json,
        planner_entry: planner_entry.chat_json,
        diagnoser_entry: diagnoser_entry.chat_json,
    }
    old_replay = client.REPLAY

    try:
        for module in originals:
            module.chat_json = fake_chat_json
        client.REPLAY = str(FIXTURES)

        result = run_sysdoctor(
            question,
            trace_path=str(trace_path),
            max_parallel=max_parallel,
            timeout=timeout,
        )
    finally:
        for module, original in originals.items():
            module.chat_json = original
        client.REPLAY = old_replay

    metrics = analyze_trace(load_trace(str(trace_path)))
    requirements = check_requirements(load_trace(str(trace_path)))
    board = json.loads(Path(result["board_path"]).read_text(encoding="utf-8"))
    correctness = audit(board, {"disk:/var", "log:t1"})

    # 生成时序图 + 甘特图，答辩时和 report.md 一起展示。
    render_file(str(trace_path), str(out_dir / "trace.md"), title="SysDoctor 离线演示")

    print(f"status: {result['status']}（partial={result['partial']}）")
    print(f"report: {result['report_path']}")
    print(f"trace:  {result['trace']}")
    print(f"board:  {result['board_path']}")
    print(f"duration_ms: {metrics['duration_ms']:.1f}")
    print(f"peak_parallel: {metrics['peak_parallel']}")
    print(f"interaction_pairs: {metrics['interaction_pairs']}")

    print("\n== 赛题要求检查 ==")
    for item in requirements:
        print(f"[{'PASS' if item.passed else 'FAIL'}] {item.name}: {item.detail}")

    print("\n== 正确性审计 ==")
    for ok, text in correctness:
        print(f"[{'PASS' if ok else 'FAIL'}] {text}")

    passed = (
        result["status"] == "ok"
        and all(item.passed for item in requirements)
        and all(ok for ok, _ in correctness)
    )
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    """命令行入口；返回退出码而不是直接 sys.exit，方便测试。"""
    parser = argparse.ArgumentParser(description="SysDoctor 离线全链路演示（回放探针 + 假模型）")
    parser.add_argument(
        "--out",
        default="runs/offline-demo",
        help="输出目录（默认 runs/offline-demo）",
    )
    parser.add_argument(
        "--question",
        default="服务从昨晚开始很慢，偶尔 502，帮我查一下",
        help="用户故障描述",
    )
    parser.add_argument("--max-parallel", type=int, default=4, help="DAG 最大并发")
    parser.add_argument("--timeout", type=float, default=10.0, help="单步消息超时秒数")
    args = parser.parse_args(argv)

    return run(Path(args.out), args.question, args.max_parallel, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
