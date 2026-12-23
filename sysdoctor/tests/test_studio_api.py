"""CoAgentOS Studio v2（多轮会话、Diff 引擎、遥测穿透与效率分析）离线单元测试。"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core import llm  # noqa: E402
from sysdoctor_core.base import BaseAgent  # noqa: E402
from sysdoctor_core.bus import Bus, Msg  # noqa: E402
from sysdoctor_core.studio import diff_engine, sessions as session_mod  # noqa: E402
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
    assert abs(critical_path_ms(task_intervals(parallel)) - 700.0) < 1.0


def test_llm_telemetry_hook_propagates_to_agent_thread(tmp_path, monkeypatch):
    seen = []

    def fake_post(agent, query, timeout):
        return "<think>线程上下文穿透验证</think>ok"

    monkeypatch.setattr(llm, "_post", fake_post)

    class _ChatAgent(BaseAgent):
        def handle(self, msg: Msg) -> dict:
            think, text = llm.chat_messages(self.name, [{"role": "user", "content": "hi"}])
            return {"status": "ok", "think": think, "text": text}

    bus = Bus(str(tmp_path / "trace.jsonl"))
    token = llm.set_telemetry_hook(seen.append)
    agent = _ChatAgent("tester", bus)
    try:
        agent.start()
        reply = bus.ask("user", "tester", "task", {}, timeout=5)
        assert reply.body["text"] == "ok"
        assert "线程上下文穿透验证" in reply.body["think"]
    finally:
        agent.stop()
        llm.reset_telemetry_hook(token)
        bus.close()

    assert [e["ev"] for e in seen] == ["llm_call_start", "llm_call_end"]
    assert seen[1]["ok"] is True


def test_session_store_intent_and_sandbox_diff(tmp_path):
    store = session_mod.SessionStore(tmp_path / "sessions")
    s = store.create_session(title="test", scenario="composed", mode="replay_mock")
    assert session_mod.classify_user_intent("服务很慢 502", False) == "diagnose"
    assert session_mod.classify_user_intent("接口 502 并给出修复 Diff", False) == "diagnose"
    assert session_mod.classify_user_intent("为什么会出现 502？解释 log:t1", True) == "followup"
    assert session_mod.classify_user_intent("给我修复补丁 diff", True) == "patch"
    assert session_mod.classify_user_intent("对比串行和并行耗时", True) == "compare"

    store.append_message(s["id"], {"role": "user", "content": "hi"})
    loaded = store.get_session(s["id"])
    assert loaded is not None and len(loaded["messages"]) == 1
    assert store.delete_session(s["id"]) is True

    # Diff safety: blocks traversal & secret paths
    for bad in ("../etc/passwd", ".env.local", ".git/config", "/etc/shadow"):
        try:
            diff_engine.safe_resolve(tmp_path, bad)
            raise AssertionError(f"应拦截危险路径: {bad}")
        except ValueError:
            pass

    d = diff_engine.build_unified_diff("app/demo.py", "a = 1\n", "a = 2\n", summary="update")
    assert d["added"] == 1 and d["removed"] == 1
    applied = diff_engine.apply_patch_to_sandbox(tmp_path / "sandbox", d)
    assert applied["ok"] is True
    assert Path(applied["sandbox_path"]).read_text(encoding="utf-8") == "a = 2\n"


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

    req = studio.RunRequest(scenario="composed", mode="replay_mock", compare=True, max_parallel=4, sim_delay_ms=20)
    accepted = studio.api_run(req)
    assert accepted["accepted"] is True

    deadline = time.time() + 10.0
    while studio.STATE.running and time.time() < deadline:
        time.sleep(0.05)

    bundle = studio.STATE.last_run
    assert bundle is not None and bundle["simulated"] is True
    assert bundle["primary"]["status"] == "ok"
    assert bundle["efficiency"]["meets_20pct"] is True
    assert bundle["primary"]["metrics"]["peak_parallel"] == 4

    diffs = studio._enrich_diffs(bundle["primary"]["board"], "服务 502", "composed")
    assert any(d["path"] == "app/demo_svc.py" for d in diffs)
    assert any("10-coagent-limits.conf" in d["path"] for d in diffs)
    assert all(d["risk"] != "deny" for d in diffs)
