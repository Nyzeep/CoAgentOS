"""CoAgentOS Studio 后端与新增效率/遥测能力的离线单元测试。"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core import llm  # noqa: E402
from sysdoctor_core.trace_eval import analyze_efficiency, critical_path_ms, task_intervals  # noqa: E402


def test_critical_path_and_analyze_efficiency():
    serial = [
        {"ts": 0.0, "ev": "run_start"},
        {"ts": 0.0, "ev": "task_start", "task": "t_resource", "deps": []},
        {"ts": 0.5, "ev": "task_end", "task": "t_resource", "state": "done"},
        {"ts": 0.5, "ev": "task_start", "task": "t_disk", "deps": []},
        {"ts": 1.0, "ev": "task_end", "task": "t_disk", "state": "done"},
        {"ts": 1.0, "ev": "task_start", "task": "t_network", "deps": []},
        {"ts": 1.5, "ev": "task_end", "task": "t_network", "state": "done"},
        {"ts": 1.5, "ev": "task_start", "task": "t_log", "deps": []},
        {"ts": 2.0, "ev": "task_end", "task": "t_log", "state": "done"},
        {"ts": 2.0, "ev": "task_start", "task": "t_diag", "deps": ["t_resource", "t_disk", "t_network", "t_log"]},
        {"ts": 2.2, "ev": "task_end", "task": "t_diag", "state": "done"},
        {"ts": 2.2, "ev": "run_end"},
    ]
    parallel = [
        {"ts": 0.0, "ev": "run_start"},
        {"ts": 0.0, "ev": "task_start", "task": "t_resource", "deps": []},
        {"ts": 0.0, "ev": "task_start", "task": "t_disk", "deps": []},
        {"ts": 0.0, "ev": "task_start", "task": "t_network", "deps": []},
        {"ts": 0.0, "ev": "task_start", "task": "t_log", "deps": []},
        {"ts": 0.5, "ev": "task_end", "task": "t_resource", "state": "done"},
        {"ts": 0.5, "ev": "task_end", "task": "t_disk", "state": "done"},
        {"ts": 0.5, "ev": "task_end", "task": "t_network", "state": "done"},
        {"ts": 0.5, "ev": "task_end", "task": "t_log", "state": "done"},
        {"ts": 0.5, "ev": "task_start", "task": "t_diag", "deps": ["t_resource", "t_disk", "t_network", "t_log"]},
        {"ts": 0.7, "ev": "task_end", "task": "t_diag", "state": "done"},
        {"ts": 0.7, "ev": "run_end"},
    ]
    eff = analyze_efficiency(serial, parallel)
    assert eff["meets_20pct"] is True
    assert eff["speedup"] > 3.0
    assert eff["parallel_peak_parallel"] == 4
    assert eff["amdahl_max_4x"] > 3.0
    assert abs(critical_path_ms(task_intervals(parallel)) - 700.0) < 1.0


def test_llm_telemetry_hook_captures_think_and_prefix_hash(monkeypatch):
    events = []

    def fake_post(agent, query, timeout):
        return '<think>先核对磁盘空间再定级</think>{"severities":["high"]}'

    monkeypatch.setattr(llm, "_post", fake_post)
    token = llm.set_telemetry_hook(events.append)
    try:
        from sysdoctor_core.schemas import SeverityReport

        parsed = llm.chat_json("storage_analyst", "sys", "usr", SeverityReport)
        assert parsed.severities == ["high"]
    finally:
        llm.reset_telemetry_hook(token)

    assert [e["ev"] for e in events] == ["llm_call_start", "llm_call_end"]
    assert "先核对磁盘空间" in events[1]["think_preview"]
    assert len(events[1]["prefix_hash"]) == 12
    assert events[1]["ok"] is True


def test_studio_endpoints_and_compare_run():
    from sysdoctor_core.studio import server as studio

    ov = studio.api_overview()
    assert len(ov["scenarios"]) >= 5
    assert ov["archived"]["live_direct"]["meets_20pct"] is True

    models = studio.api_models()
    assert any(m["id"] == "qwen3.5-9b-w4a16" for m in models["catalog"]["models"])

    vllm_t4 = studio.api_vllm_command("qwen3.5-9b-w4a16", "t4")
    assert "TRITON_ATTN" in vllm_t4["command"]
    assert "enable_thinking" in vllm_t4["command"]

    req = studio.RunRequest(
        scenario="composed",
        mode="replay_mock",
        compare=True,
        max_parallel=4,
        sim_delay_ms=20,
    )
    accepted = studio.api_run(req)
    assert accepted["accepted"] is True

    deadline = time.time() + 10.0
    while studio.STATE.running and time.time() < deadline:
        time.sleep(0.05)

    assert studio.STATE.last_run is not None
    bundle = studio.STATE.last_run
    assert bundle["simulated"] is True
    assert bundle["primary"]["status"] == "ok"
    assert bundle["efficiency"]["meets_20pct"] is True
    assert bundle["primary"]["metrics"]["peak_parallel"] == 4
