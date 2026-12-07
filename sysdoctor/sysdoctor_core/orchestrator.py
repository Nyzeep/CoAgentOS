"""SysDoctor 总控编排器：创建父子智能体、启动一次完整诊断。

这层只负责生命周期和入口参数，不承载诊断逻辑：
    Planner 负责拆任务和派任务；Analyst/Diagnoser/Reviewer/Reporter 各自处理业务。
"""

import importlib
import json
from pathlib import Path

from sysdoctor_core.bus import Bus
from tools.sysprobe import client

# 角色名 -> (模块, 类名)。这一份表只负责装配；能力标签仍以各 config.json 为准。
ROLES = {
    "planner": ("agents.planner.entry", "PlannerAgent"),
    "resource_analyst": ("agents.resource_analyst.entry", "ResourceAnalyst"),
    "storage_analyst": ("agents.storage_analyst.entry", "StorageAnalyst"),
    "network_analyst": ("agents.network_analyst.entry", "NetworkAnalyst"),
    "log_analyst": ("agents.log_analyst.entry", "LogAnalyst"),
    "diagnoser": ("agents.diagnoser.entry", "DiagnoserAgent"),
    "reviewer": ("agents.reviewer.entry", "ReviewerAgent"),
    "reporter": ("agents.reporter.entry", "ReporterAgent"),
}


def run_sysdoctor(
    question: str,
    *,
    trace_path: str,
    max_parallel: int = 4,
    timeout: float = 600.0,
) -> dict:
    """运行一次完整诊断，返回黑板结果摘要。

    question     : 用户故障描述
    trace_path   : JSONL trace 输出路径；report.md 写在同一目录
    max_parallel : DAG 最大并发；串行基线传 1
    timeout      : 单次消息等待上限
    """
    trace = Path(trace_path)
    trace.parent.mkdir(parents=True, exist_ok=True)
    bus = Bus(str(trace))
    bus.register("user")

    agents = {}
    registry = {}
    error = ""
    try:
        agents_dir = Path(__file__).resolve().parents[1] / "agents"
        for role, (module_name, class_name) in ROLES.items():
            cfg = json.loads((agents_dir / role / "config.json").read_text(encoding="utf-8"))
            cls = getattr(importlib.import_module(module_name), class_name)
            agents[role] = cls(role, bus, timeout=timeout)
            registry[role] = cfg.get("capabilities", [])

        for agent in agents.values():
            agent.registry = registry
            agent.start()

        bus.log("run_start", mode="sysdoctor", max_parallel=max_parallel, question=question)
        brief = client.brief()
        bus.ask(
            "user",
            "planner",
            "job",
            {
                "task_id": "job",
                "question": question,
                "brief": brief,
                "max_parallel": max_parallel,
            },
            timeout=timeout,
        )
        result = bus.get_result("job") or {"status": "failed", "need": "planner 没有写入 job 结果"}
    except Exception as exc:
        error = str(exc)[:500]
        result = {"status": "failed", "need": error}
    finally:
        bus.log("run_end", error=error)
        for agent in agents.values():
            agent.stop(wait=0.5)
        bus.close()

    report_markdown = (result.get("report") or {}).get("markdown", "")
    report_path = trace.parent / "report.md"
    if report_markdown:
        report_path.write_text(report_markdown, encoding="utf-8")

    # trace 只写事件不写正文，方便统计时序；黑板正文单独落盘，便于排查
    # “模型到底给出了什么诊断”。两者分工不同，避免 trace 被大字段撑爆。
    board_path = trace.with_suffix(".board.json")
    board_path.write_text(json.dumps(bus.board, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "status": result.get("status", "failed"),
        "states": result.get("states", {}),
        "report": result.get("report", {}),
        "report_path": str(report_path) if report_markdown else "",
        "trace": str(trace),
        "board_path": str(board_path),
        "error": error,
    }
