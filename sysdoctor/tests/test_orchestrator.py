"""父子 Agent 端到端编排的离线测试。"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agents.diagnoser.entry as diagnoser_entry      # noqa: E402
import agents.planner.entry as planner_entry          # noqa: E402
import agents.reviewer.entry as reviewer_entry        # noqa: E402
from sysdoctor_core import base                       # noqa: E402
from sysdoctor_core.orchestrator import run_sysdoctor  # noqa: E402
from sysdoctor_core.schemas import (                  # noqa: E402
    Diagnosis,
    Finding,
    Findings,
    Plan,
    Review,
    RootCause,
    Subtask,
)
from sysdoctor_core.trace_eval import analyze_trace, load_trace  # noqa: E402
from tools.sysprobe import client                     # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "sysprobe")


def _fake_model(agent, system, user, model_cls, **kwargs):
    """按 schema 返回固定对象；用 agent 名选择对应领域的合法证据。"""
    _ = system, user, kwargs
    if model_cls is Plan:
        ids = {"cpu_mem": "t_resource", "disk": "t_disk", "network": "t_network", "log": "t_log"}
        return Plan(subtasks=[Subtask(id=tid, capability=cap, focus="测试", depends_on=[]) for cap, tid in ids.items()])

    if model_cls is Findings:
        # 假模型也留一点执行时间：否则四个任务可能在微秒级首尾相接，
        # trace 峰值无法证明调度器确实打开了四条 worker。
        time.sleep(0.02)
        evidence = {
            "resource_analyst": "proc:4242",
            "storage_analyst": "disk:/var",
            "network_analyst": "tcp:states",
            "log_analyst": "log:t1",
        }[agent]
        return Findings(status="ok", findings=[Finding(title=f"{agent} 发现异常", severity="high", evidence=[evidence])])

    if model_cls is Diagnosis:
        return Diagnosis(
            root_causes=[RootCause(id="rc1", summary="demo-svc 持续写失败日志并伴随磁盘压力", findings=["t_resource#0", "t_disk#0", "t_network#0", "t_log#0"], confidence=0.8)],
            actions=[],
        )

    if model_cls is Review:
        return Review(verdict="approve", issues=[])

    raise TypeError(f"未准备的 schema: {model_cls}")


def test_orchestrator_parent_child_end_to_end(monkeypatch, tmp_path):
    """回放探针 + 假模型跑完整 DAG，验证并行、交互和报告生成。"""
    monkeypatch.setattr(client, "REPLAY", FIXTURES)
    for module in (base, planner_entry, diagnoser_entry, reviewer_entry):
        monkeypatch.setattr(module, "chat_json", _fake_model)

    trace = tmp_path / "trace.jsonl"
    result = run_sysdoctor(
        "服务很慢，怀疑磁盘和日志有问题",
        trace_path=str(trace),
        max_parallel=4,
        timeout=10,
    )

    assert result["status"] == "ok"
    assert result["report_path"]
    assert "demo-svc" in result["report"]["markdown"]

    metrics = analyze_trace(load_trace(str(trace)))
    assert metrics["peak_parallel"] == 4
    assert metrics["dependency_violation_count"] == 0
    assert metrics["assignment_count"] >= 4
    assert metrics["interaction_pair_count"] >= 3
    assert metrics["agent_type_count"] >= 4
