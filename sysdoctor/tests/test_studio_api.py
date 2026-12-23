"""CoAgentOS Studio v2 HTTP/SSE integration, security, diff sandbox, and telemetry tests."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core import llm  # noqa: E402
from sysdoctor_core.base import BaseAgent  # noqa: E402
from sysdoctor_core.bus import Bus, Msg  # noqa: E402
from sysdoctor_core.studio import diff_engine, server as studio, sessions as session_mod  # noqa: E402
from sysdoctor_core.trace_eval import analyze_efficiency, critical_path_ms, task_intervals  # noqa: E402


def _has_testclient() -> bool:
    try:
        from fastapi.testclient import TestClient  # noqa: F401

        return True
    except RuntimeError:
        return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_sse_lines(lines) -> list[dict]:
    """Parse SSE `data:` JSON frames while ignoring keepalive comments."""
    frames: list[dict] = []
    buf: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        line = line.rstrip("\r\n")
        if not line:
            if buf:
                data_str = "\n".join(buf)
                buf.clear()
                frames.append(json.loads(data_str))
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            buf.append(line[5:].lstrip())
    if buf:
        frames.append(json.loads("\n".join(buf)))
    return frames


@contextmanager
def _studio_client():
    """Yield a real HTTP/SSE client backed by FastAPI TestClient or ephemeral uvicorn."""
    if _has_testclient():
        from fastapi.testclient import TestClient

        with TestClient(studio.app) as client:
            yield ("testclient", client)
        return

    import uvicorn

    port = _free_port()
    config = uvicorn.Config(studio.app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = requests.get(f"{base}/api/health", timeout=0.5)
            if r.status_code == 200:
                break
        except requests.RequestException:
            time.sleep(0.05)
    try:
        yield ("uvicorn", (base, requests.Session()))
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


def _req(handle, method: str, path: str, **kwargs):
    kind, client = handle
    if kind == "testclient":
        return client.request(method, path, **kwargs)
    base, sess = client
    return sess.request(method, f"{base}{path}", timeout=kwargs.pop("timeout", 20.0), **kwargs)


def _stream_post(handle, path: str, json_body: dict, headers: dict | None = None):
    kind, client = handle
    if kind == "testclient":
        with client.stream("POST", path, json=json_body, headers=headers) as resp:
            assert resp.status_code == 200
            return _parse_sse_lines(resp.iter_lines())
    base, sess = client
    with sess.post(f"{base}{path}", json=json_body, headers=headers, stream=True, timeout=30.0) as resp:
        assert resp.status_code == 200
        return _parse_sse_lines(resp.iter_lines(decode_unicode=True))


@pytest.fixture
def isolated_studio(tmp_path, monkeypatch):
    """Isolate Studio storage directories and runtime state per test."""
    coagent_dir = tmp_path / ".coagent"
    models_dir = coagent_dir / "models"
    runs_dir = coagent_dir / "runs"
    sessions_dir = coagent_dir / "sessions"
    sandbox_dir = coagent_dir / "sandbox"
    for d in (models_dir, runs_dir, sessions_dir, sandbox_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(studio, "COAGENT_DIR", coagent_dir)
    monkeypatch.setattr(studio, "MODELS_DIR", models_dir)
    monkeypatch.setattr(studio, "STUDIO_RUNS_DIR", runs_dir)
    monkeypatch.setattr(studio, "SESSIONS_DIR", sessions_dir)
    monkeypatch.setattr(studio, "SANDBOX_DIR", sandbox_dir)
    monkeypatch.setattr(studio, "STORE", session_mod.SessionStore(sessions_dir))
    monkeypatch.delenv("COAGENT_TOKEN", raising=False)

    saved_cfg = dict(studio.STATE.config)
    saved_dl = dict(studio.STATE.download_state)
    saved_job = studio.STATE.active_download_job_id
    saved_last = studio.STATE.last_run
    studio.STATE.download_state = {
        "status": "idle",
        "job_id": "",
        "pct": 0.0,
        "repo": "",
        "source": "",
        "message": "",
    }
    studio.STATE.active_download_job_id = ""
    studio.STATE.last_run = None
    try:
        with _studio_client() as handle:
            yield handle, {"coagent_dir": coagent_dir, "models_dir": models_dir, "sandbox_dir": sandbox_dir}
    finally:
        with studio.STATE.lock:
            studio.STATE.config.clear()
            studio.STATE.config.update(saved_cfg)
            studio.STATE.download_state = saved_dl
            studio.STATE.active_download_job_id = saved_job
            studio.STATE.last_run = saved_last
            studio.STATE.download_cancel_events.clear()
            studio.STATE.session_cancels.clear()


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


def test_diff_engine_secret_blocking_and_benign_allows(tmp_path):
    """Block sensitive paths without over-blocking benign source files like tokenizer.py."""
    for bad in (
        "../etc/passwd",
        ".env",
        ".env.local",
        ".git/config",
        "/etc/shadow",
        "AIOS/aios/config/config.yaml",
        "certs/server.pem",
        "id_rsa",
        ".ssh/id_ed25519",
        "config/my_secret.yaml",
        "config/db_password.txt",
        "config/credentials.json",
    ):
        with pytest.raises(ValueError):
            diff_engine.safe_resolve(tmp_path, bad)

    # Benign names must NOT be blocked by overly broad *token*/*key* patterns
    for good in ("src/tokenizer.py", "app/monkey.py", "etc/systemd/system/demo.service.d/10-limits.conf"):
        resolved = diff_engine.safe_resolve(tmp_path, good)
        assert resolved.is_relative_to(tmp_path.resolve())


def test_health_overview_models_and_vllm_source(isolated_studio, monkeypatch):
    handle, dirs = isolated_studio

    r_health = _req(handle, "GET", "/api/health")
    assert r_health.status_code == 200
    h = r_health.json()
    assert h["ok"] is True and h["status"] == "ok"

    r_ov = _req(handle, "GET", "/api/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert len(ov["scenarios"]) >= 5
    assert ov["default_model_id"] == "qwen3-8b-awq"
    assert ov["archived"]["live_direct"]["meets_20pct"] is True

    # Seed a fake local model directory to verify /api/models actually scans MODELS_DIR
    fake_model = dirs["models_dir"] / "Qwen--Qwen3-8B-AWQ"
    fake_model.mkdir()
    (fake_model / "config.json").write_text('{"model_type":"qwen3"}', encoding="utf-8")
    (fake_model / "model.safetensors").write_bytes(b"weights")

    # /api/models must be fast and never execute slow HTTP probes
    monkeypatch.setattr(
        studio,
        "probe_openai_endpoint",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("/api/models 不得执行 HTTP 探测")),
    )
    t0 = time.perf_counter()
    r_models = _req(handle, "GET", "/api/models")
    elapsed = time.perf_counter() - t0
    assert r_models.status_code == 200
    assert elapsed < 2.0
    mdata = r_models.json()
    models = mdata["catalog"]["models"]
    assert all("compliance" in m and "compliance_label" in m for m in models)
    assert any(m["id"] == "qwen3-8b-awq" and m.get("default") for m in models)
    assert any(lm["name"] == "Qwen--Qwen3-8B-AWQ" for lm in mdata["local_models"])

    # Per-source vLLM command resolution
    r_ms = _req(handle, "GET", "/api/vllm-command?model_id=qwen3.5-9b-awq&gpu=t4&source=modelscope")
    assert r_ms.status_code == 200
    assert "--quantization awq" in r_ms.json()["command"]
    r_hf = _req(handle, "GET", "/api/vllm-command?model_id=qwen3.5-9b-awq&gpu=t4&source=huggingface")
    assert r_hf.status_code == 200
    assert "--quantization compressed-tensors" in r_hf.json()["command"]
    r_empty_ms = _req(handle, "GET", "/api/vllm-command?model_id=qwen3.5-2b-awq&gpu=t4&source=modelscope")
    assert r_empty_ms.status_code == 200
    assert r_empty_ms.json()["actual_source"] == "huggingface"
    assert r_empty_ms.json()["source_warning"]

    # Round 3: gpu_presets, cloud_providers, vram_warning, rtx4090, and /api/env deploy_recommendation
    assert len(mdata.get("gpu_presets") or []) == 7
    assert any(c["id"] == "baichuan" for c in (mdata.get("cloud_providers") or []))

    r_4060_8b = _req(handle, "GET", "/api/vllm-command?model_id=qwen3-8b-awq&gpu=rtx4060&source=modelscope")
    assert r_4060_8b.status_code == 200
    d_4060_8b = r_4060_8b.json()
    assert d_4060_8b["vram_warning"] and "--max-model-len 4096" in d_4060_8b["command"]

    r_4060_4b = _req(handle, "GET", "/api/vllm-command?model_id=qwen3-4b-awq&gpu=rtx4060&source=modelscope")
    assert r_4060_4b.status_code == 200 and not r_4060_4b.json()["vram_warning"]

    r_4090 = _req(handle, "GET", "/api/vllm-command?model_id=qwen3-8b-awq&gpu=rtx4090&source=modelscope")
    assert r_4090.status_code == 200
    assert "--max-model-len 16384" in r_4090.json()["command"]
    assert not r_4090.json()["vram_warning"]

    r_env = _req(handle, "GET", "/api/env")
    assert r_env.status_code == 200
    assert r_env.json().get("deploy_recommendation", {}).get("recommended_mode") in ("local", "local_light_or_cloud")


def test_sessions_crud_multiturn_sse_cancel_and_honest_mode(isolated_studio, monkeypatch):
    handle, _ = isolated_studio

    # CRUD
    r_create = _req(handle, "POST", "/api/sessions", json={"title": "初始会话", "scenario": "composed", "mode": "replay_mock"})
    assert r_create.status_code == 200
    sid = r_create.json()["id"]

    assert _req(handle, "PATCH", f"/api/sessions/{sid}", json={"title": "   "}).status_code == 400
    r_patch = _req(handle, "PATCH", f"/api/sessions/{sid}", json={"title": "重命名会话"})
    assert r_patch.status_code == 200 and r_patch.json()["title"] == "重命名会话"
    assert any(s["id"] == sid for s in _req(handle, "GET", "/api/sessions").json()["items"])

    # Turn 1: diagnose via real SSE streaming
    frames = _stream_post(
        handle,
        f"/api/sessions/{sid}/chat",
        {"text": "服务很慢 502", "scenario": "composed", "mode": "replay_mock", "max_parallel": 4, "sim_delay_ms": 15},
    )
    types = [f["type"] for f in frames]
    assert "step_update" in types
    assert "content_delta" in types
    assert "assistant_msg" in types
    assert "turn_done" in types
    assert all(f["simulated"] is True for f in frames)
    end_frame = next(f for f in frames if f["type"] == "turn_done")
    assert end_frame["payload"]["ok"] is True

    # Turn 2: follow-up turn produces thinking_delta + content_delta + turn_done
    assert session_mod.classify_user_intent("为什么 diff 里有 sysctl？", True) == "followup"
    frames2 = _stream_post(
        handle,
        f"/api/sessions/{sid}/chat",
        {"text": "为什么会出现 502？解释 log:t1", "mode": "replay_mock"},
    )
    types2 = [f["type"] for f in frames2]
    assert "thinking_delta" in types2
    assert "content_delta" in types2
    assert "turn_done" in types2

    # Honest mode: live_aios with missing sysprobe binary MUST flag simulated=True & probe_warning
    monkeypatch.setattr(studio.probe_client, "BIN", str(Path("/nonexistent/sysprobe-missing")))
    monkeypatch.setattr(
        studio,
        "run_sysdoctor",
        lambda *args, **kwargs: {
            "status": "ok",
            "partial": False,
            "error": "",
            "board_path": str(studio.STUDIO_RUNS_DIR / "missing.json"),
            "metrics": {"duration_ms": 12.0, "peak_parallel": 1},
            "report": {"markdown": "ok", "summary": "ok"},
        },
    )
    # Create an empty trace file expected by load_trace
    real_load_trace = studio.load_trace
    monkeypatch.setattr(studio, "load_trace", lambda p: [] if not Path(p).exists() else real_load_trace(p))
    frames_live = _stream_post(
        handle,
        f"/api/sessions/{sid}/chat",
        {"text": "重新诊断", "scenario": "composed", "mode": "live_aios", "max_parallel": 2},
    )
    a_frame = next(f for f in frames_live if f["type"] == "assistant_msg")
    assert a_frame["simulated"] is True
    assert a_frame["payload"]["message"]["meta"]["probe_mode"] == "replay"
    assert a_frame["payload"]["message"]["meta"]["probe_warning"]

    # Cancel endpoint (active cancel event triggers cancelled turn)
    r_idle_cancel = _req(handle, "POST", f"/api/sessions/{sid}/cancel")
    assert r_idle_cancel.status_code == 200 and r_idle_cancel.json()["cancelled"] is False

    entered = threading.Event()

    def slow_run(*args, **kwargs):
        entered.set()
        cancel_ev = kwargs.get("cancel_event")
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if cancel_ev and cancel_ev.is_set():
                return {
                    "status": "cancelled",
                    "partial": True,
                    "error": "cancelled",
                    "board_path": str(studio.STUDIO_RUNS_DIR / "missing.json"),
                    "metrics": {"duration_ms": 10.0, "peak_parallel": 1},
                    "report": {"markdown": "", "summary": ""},
                }
            time.sleep(0.02)
        raise AssertionError("cancel_event 未被触发")

    monkeypatch.setattr(studio, "run_sysdoctor", slow_run)

    cancel_result = {}

    def trigger_cancel():
        assert entered.wait(timeout=3.0)
        rc = _req(handle, "POST", f"/api/sessions/{sid}/cancel")
        cancel_result.update(rc.json())

    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()
    frames_cancel = _stream_post(
        handle,
        f"/api/sessions/{sid}/chat",
        {"text": "重新诊断", "scenario": "composed", "mode": "replay_mock", "max_parallel": 2},
    )
    t.join(timeout=3.0)
    assert cancel_result.get("cancelled") is True
    td_cancel = next(f for f in frames_cancel if f["type"] == "turn_done")
    assert td_cancel["payload"]["status"] == "cancelled"
    assert td_cancel["payload"]["cancelled"] is True

    # Delete
    assert _req(handle, "DELETE", f"/api/sessions/{sid}").status_code == 200
    assert _req(handle, "GET", f"/api/sessions/{sid}").status_code == 404


def test_sandbox_apply_verify_and_rollback(isolated_studio):
    handle, dirs = isolated_studio
    sid = _req(handle, "POST", "/api/sessions", json={"title": "沙盒测试"}).json()["id"]

    good_diff = diff_engine.build_unified_diff(
        "app/valid.py",
        "x = 1\n",
        "x = 2\n",
        summary="update constant",
        language="python",
        source="template",
    )
    # Seed pre-existing file to verify snapshot restore on rollback
    existing = dirs["sandbox_dir"] / "app" / "valid.py"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("x = 1\n", encoding="utf-8")

    new_diff = diff_engine.build_unified_diff(
        "etc/check.json",
        "",
        '{"ok": true}\n',
        summary="new json",
        language="json",
        source="template",
    )
    studio.STORE.update_session(sid, latest_diffs=[good_diff, new_diff])

    r_ap1 = _req(handle, "POST", f"/api/sessions/{sid}/apply-patch", json={"path": "app/valid.py"})
    assert r_ap1.status_code == 200 and existing.read_text(encoding="utf-8") == "x = 2\n"
    r_ap2 = _req(handle, "POST", f"/api/sessions/{sid}/apply-patch", json={"path": "etc/check.json"})
    assert r_ap2.status_code == 200
    created_json = dirs["sandbox_dir"] / "etc" / "check.json"
    assert created_json.is_file()

    r_ver = _req(handle, "POST", f"/api/sessions/{sid}/verify-sandbox")
    assert r_ver.status_code == 200
    ver = r_ver.json()
    assert ver["ok"] is True and ver["failed"] == 0 and ver["passed"] >= 2

    r_rb = _req(handle, "POST", f"/api/sessions/{sid}/rollback", json={})
    assert r_rb.status_code == 200
    rb = r_rb.json()
    assert rb["ok"] is True
    assert "app/valid.py" in rb["restored"]
    assert "etc/check.json" in rb["deleted"]
    assert existing.read_text(encoding="utf-8") == "x = 1\n"
    assert not created_json.exists()


def test_security_probe_traversal_crlf_and_bearer_auth(isolated_studio, monkeypatch):
    handle, dirs = isolated_studio

    # 1. /api/probe must NOT leak stored API key to a different origin and must NOT mutate global llm state
    with studio.STATE.lock:
        studio.STATE.config["llm_base_url"] = "https://trusted.example.com/v1"
        studio.STATE.config["llm_api_key"] = "sk-super-secret-value"
        studio.STATE.config["llm_model"] = "qwen3-8b"
    orig_kernel, orig_model = llm.KERNEL, llm.MODEL_NAME
    captured_keys: list[str] = []

    def fake_probe_openai(base_url, api_key, model, timeout=10.0):
        captured_keys.append(api_key)
        return [studio.ProbeResult("端点对话调用", "PASS", "ok", latency_ms=1.0)]

    def fake_probe_kernel(kernel_url, timeout=10.0):
        return [studio.ProbeResult("内核连通", "PASS", "ok", latency_ms=1.0)]

    def fake_probe_llm(fn, timeout=30.0):
        rt = llm.get_runtime_config()
        assert rt["kernel_url"] == "http://127.0.0.1:9999"
        assert rt["model_name"] == "other-model"
        assert llm.KERNEL == orig_kernel and llm.MODEL_NAME == orig_model
        return studio.ProbeResult("项目 LLM 层（/query）", "PASS", "ok", latency_ms=1.0)

    monkeypatch.setattr(studio, "probe_openai_endpoint", fake_probe_openai)
    monkeypatch.setattr(studio, "probe_kernel", fake_probe_kernel)
    monkeypatch.setattr(studio, "probe_llm_layer", fake_probe_llm)

    r_evil = _req(
        handle,
        "POST",
        "/api/probe",
        json={"base_url": "https://attacker.invalid/v1", "kernel_url": "http://127.0.0.1:9999", "model": "other-model"},
    )
    assert r_evil.status_code == 200
    assert captured_keys[-1] == "", "严禁把已保存 API Key 泄露给不同 origin 的 probe URL"
    assert llm.KERNEL == orig_kernel and llm.MODEL_NAME == orig_model, "probe 不得污染全局 llm.KERNEL/MODEL_NAME"

    r_same = _req(
        handle,
        "POST",
        "/api/probe",
        json={"base_url": "https://trusted.example.com/v1", "kernel_url": "http://127.0.0.1:9999", "model": "other-model"},
    )
    assert r_same.status_code == 200
    assert captured_keys[-1] == "sk-super-secret-value"

    # 2. /api/models/download rejects target_dir outside MODELS_DIR
    outside = str(dirs["coagent_dir"].parent / "outside_dir")
    assert _req(handle, "POST", "/api/models/download", json={"model": "qwen3-8b-awq", "target_dir": outside}).status_code == 400
    assert _req(handle, "POST", "/api/models/download", json={"model": "qwen3-8b-awq", "target_dir": "../escape"}).status_code == 400

    # 3. /api/runs/{run_id} rejects traversal
    for bad_id in ("..%2Fsecret", "bad..id", "a%2Fb"):
        assert _req(handle, "GET", f"/api/runs/{bad_id}").status_code in (400, 404)

    # Direct endpoint validation check for unencoded traversal
    with pytest.raises(studio.HTTPException) as exc_info:
        studio.api_get_run("../secret")
    assert exc_info.value.status_code == 400

    # 4. /api/config rejects CR/LF injection
    assert _req(handle, "POST", "/api/config", json={"llm_model": "qwen3-8b\r\nEVIL=1", "save_env_local": True}).status_code == 400
    assert _req(handle, "POST", "/api/config", json={"llm_api_key": "abc\nINJECT=2", "save_env_local": True}).status_code == 400

    # 5. Optional COAGENT_TOKEN Bearer auth enforced on /api/* except /api/health
    monkeypatch.setenv("COAGENT_TOKEN", "tok-verify-123")
    assert _req(handle, "GET", "/api/health").status_code == 200
    assert _req(handle, "GET", "/api/overview").status_code == 401
    assert _req(handle, "GET", "/api/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert _req(handle, "GET", "/api/overview", headers={"Authorization": "Bearer tok-verify-123"}).status_code == 200


def test_download_sse_status_and_error_clears_409(isolated_studio, monkeypatch):
    handle, _ = isolated_studio

    def fake_download_boom(model_or_repo, *, callback=None, **kwargs):
        if callback:
            callback({"ev": "progress", "pct": 25.0, "file": "model.safetensors", "downloaded_mb": 10.0, "total_mb": 40.0})
        raise RuntimeError("boom disk full")

    monkeypatch.setattr(studio._dl_mod, "download_model", fake_download_boom)
    sub = studio.HUB.subscribe()
    try:
        r_dl = _req(handle, "POST", "/api/models/download", json={"model": "qwen3-8b-awq", "source": "modelscope"})
        assert r_dl.status_code == 200
        job_id = r_dl.json()["job_id"]

        seen_events = []
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                ev = sub.get(timeout=0.2)
            except Exception:
                continue
            if ev.get("channel") == "download":
                seen_events.append(ev["data"])
                if ev["data"].get("ev") == "state" and ev["data"].get("status") == "error":
                    break
    finally:
        studio.HUB.unsubscribe(sub)

    assert any(e.get("ev") == "progress" and e.get("status") == "downloading" and e.get("job_id") == job_id for e in seen_events)
    assert any(e.get("ev") == "state" and e.get("status") == "error" for e in seen_events)
    assert studio.STATE.download_state["status"] == "error"

    # Must NOT remain stuck at HTTP 409 after uncaught exception
    monkeypatch.setattr(
        studio._dl_mod,
        "download_model",
        lambda *args, **kwargs: {"status": "dry_run", "file_count": 1, "total_gb": 0.1},
    )
    r_retry = _req(handle, "POST", "/api/models/download", json={"model": "qwen3-8b-awq", "source": "modelscope", "dry_run": True})
    assert r_retry.status_code == 200
    deadline = time.time() + 3.0
    while studio.STATE.download_state["status"] == "downloading" and time.time() < deadline:
        time.sleep(0.05)
    assert studio.STATE.download_state["status"] == "dry_run"
