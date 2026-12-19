"""SysDoctor 总控编排器：创建父子智能体、启动一次完整诊断。

这层只负责生命周期和入口参数，不承载诊断逻辑：
    Planner 负责拆任务和派任务；Analyst/Diagnoser/Reviewer/Reporter 各自处理业务。

运行模式限制
------------
只支持 AIOS 的 `--mode local`，且仓库里 8 个 agent 目录都在。
AIOS 远程打包时只收集“当前 agent 目录”里的 .py/.txt/.json，
不会带上 `agents/planner` 等兄弟目录；这时本模块找不到角色文件，
会在 `ROLES` 装配阶段报错。比赛演示统一用本地仓库运行。
"""

import importlib
import json
import sys
from pathlib import Path

from sysdoctor_core.bus import Bus

# 把 sysdoctor/ 放进模块搜索路径，再导入 tools 和 agents。
# 为什么必须在这里做：本模块既可能被 pytest 从仓库根目录导入，也可能被
# AIOS 的 run-agent 按文件路径加载。后者的 cwd 和 sys.path 都不保证包含
# sysdoctor/，而 `tools.*`、`agents.*` 不是安装进虚拟环境的包（wheel 只打包
# sysdoctor_core），不补这一行就会出现 ModuleNotFoundError。
_SYSDOCTOR_ROOT = Path(__file__).resolve().parents[1]
if str(_SYSDOCTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_SYSDOCTOR_ROOT))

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
    log_since: str = "",
) -> dict:
    """运行一次完整诊断，返回黑板结果摘要。

    question     : 用户故障描述
    trace_path   : JSONL trace 输出路径；report.md 写在同一目录
    max_parallel : DAG 最大并发；串行基线传 1
    timeout      : 单次消息等待上限
    log_since    : 可选日志采集窗口（如 10m/2h）；空字符串用 sysprobe 默认值
    """
    trace = Path(trace_path)
    trace.parent.mkdir(parents=True, exist_ok=True)
    bus = Bus(str(trace))
    bus.register("user")

    agents = {}
    registry = {}
    error = ""
    try:
        agents_dir = _SYSDOCTOR_ROOT / "agents"
        for role, (module_name, class_name) in ROLES.items():
            cfg = json.loads((agents_dir / role / "config.json").read_text(encoding="utf-8"))
            cls = getattr(importlib.import_module(module_name), class_name)
            agents[role] = cls(role, bus, timeout=timeout)
            registry[role] = cfg.get("capabilities", [])

        for agent in agents.values():
            agent.registry = registry
            agent.start()

        bus.log("run_start", mode="sysdoctor", max_parallel=max_parallel, question=question)
        # brief 只被模型驱动 Planner（SD_PLANNER_LLM=1）使用；默认确定性计划不需要它。
        # 过去在这里无条件起一次 sysprobe brief 子进程，属于关键路径上的纯浪费；
        # 现在由 Planner 在真正需要时懒加载，job 仍保留 brief 字段以兼容显式注入。
        bus.ask(
            "user",
            "planner",
            "job",
            {
                "task_id": "job",
                "question": question,
                "max_parallel": max_parallel,
                "log_since": log_since,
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
        # partial=True 表示“有报告，但至少一个领域/审查节点没跑完”。
        # 上层演示脚本可以据此提示“覆盖不完整”，而不是把整次运行当失败。
        "partial": bool(result.get("partial", False)),
        "report": result.get("report", {}),
        "report_path": str(report_path) if report_markdown else "",
        "trace": str(trace),
        "board_path": str(board_path),
        "error": error,
    }
