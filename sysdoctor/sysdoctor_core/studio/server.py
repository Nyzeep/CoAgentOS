"""CoAgentOS Studio v2 FastAPI 后端：Codex Cloud 式多轮对话流、文件 Diff、沙盒预览、性能对比与一键部署。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

SYSDOCTOR_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = SYSDOCTOR_ROOT.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STUDIO_RUNS_DIR = REPO_ROOT / ".coagent" / "runs"
SESSIONS_DIR = REPO_ROOT / ".coagent" / "sessions"
SANDBOX_DIR = REPO_ROOT / ".coagent" / "sandbox"
STUDIO_RUNS_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
SANDBOX_DIR.mkdir(parents=True, exist_ok=True)

if str(SYSDOCTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(SYSDOCTOR_ROOT))

import agents.diagnoser.entry as diagnoser_entry  # noqa: E402
import agents.planner.entry as planner_entry  # noqa: E402
from eval.verify_correctness import audit, audit_health  # noqa: E402
from sysdoctor_core import base, llm  # noqa: E402
from sysdoctor_core.llm_probe import (  # noqa: E402
    SKIP,
    ProbeResult,
    compare_latency,
    first_latency,
    probe_kernel,
    probe_llm_layer,
    probe_openai_endpoint,
)
from sysdoctor_core.orchestrator import run_sysdoctor  # noqa: E402
from sysdoctor_core.schemas import (  # noqa: E402
    CompactDiagnosis,
    CompactRootCause,
    Plan,
    Review,
    SeverityReport,
    Subtask,
)
from sysdoctor_core.studio import diff_engine, sessions as session_mod  # noqa: E402
from sysdoctor_core.trace_eval import (  # noqa: E402
    analyze_efficiency,
    analyze_trace,
    check_requirements,
    load_trace,
    select_run,
    task_intervals,
)
from tools.sysprobe import client as probe_client  # noqa: E402

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _load_script_module(name: str, filename: str):
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载脚本模块: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_check_env = _load_script_module("coagent_check_env", "check_env.py")
_dl_mod = _load_script_module("coagent_download_model", "download_model.py")
_setup_mod = _load_script_module("coagent_setup_env", "setup_env.py")

STORE = session_mod.SessionStore(SESSIONS_DIR)

SCENARIO_CATALOG: dict[str, dict[str, Any]] = {
    "composed": {
        "id": "composed",
        "label": "组合故障（CPU + 满盘 + CLOSE_WAIT + 日志）",
        "short": "组合故障",
        "question": "服务从昨晚开始很慢，偶尔 502，帮我查一下",
        "fixture": str(REPO_ROOT / "runs" / "live-fixture"),
        "expect": ["proc:9005", "disk:/tmp/sysdoctor-composed-fault/mnt", "port:18080", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "resource-log": {
        "id": "resource-log",
        "label": "CPU 忙循环 + 错误日志",
        "short": "CPU + 日志",
        "question": "主机响应缓慢，部分请求超时，排查进程与日志",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "resource-log"),
        "expect": ["proc:20200", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "disk-log": {
        "id": "disk-log",
        "label": "挂载点写满 + 错误日志",
        "short": "满盘 + 日志",
        "question": "业务报错无法写入文件，检查磁盘与日志",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "disk-log"),
        "expect": ["disk:/tmp/sysdoctor-composed-fault/mnt", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "network-log": {
        "id": "network-log",
        "label": "CLOSE_WAIT 积压 + 错误日志",
        "short": "网络 + 日志",
        "question": "接口偶发 502，检查网络端口与错误日志",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "network-log"),
        "expect": ["port:18080", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "normal": {
        "id": "normal",
        "label": "健康主机（负对照）",
        "short": "健康巡检",
        "question": "做一次健康巡检，确认有没有明显异常",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "normal"),
        "expect": [],
        "health": True,
        "badge": "负对照",
    },
    "offline-unit": {
        "id": "offline-unit",
        "label": "最小单元测试夹具",
        "short": "单测夹具",
        "question": "服务从昨晚开始很慢，偶尔 502，帮我查一下",
        "fixture": str(SYSDOCTOR_ROOT / "tests" / "fixtures" / "sysprobe"),
        "expect": ["disk:/var", "log:t1"],
        "health": False,
        "badge": "轻量夹具",
    },
}


class EventHub:
    def __init__(self, maxlen: int = 1200) -> None:
        self._lock = threading.Lock()
        self._logs: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._clients: list[queue.Queue] = []

    def publish(self, channel: str, payload: dict[str, Any], *, level: str = "info", source: str = "system") -> dict[str, Any]:
        entry = {
            "id": uuid.uuid4().hex[:10],
            "ts": time.time(),
            "channel": channel,
            "level": level,
            "source": source,
            "data": payload,
        }
        with self._lock:
            self._logs.append(entry)
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(entry)
            except queue.Full:
                pass
        return entry

    def recent(self, limit: int = 200, source: str = "", query: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._logs)
        if source and source != "all":
            items = [e for e in items if e.get("source") == source or e.get("channel") == source]
        if query:
            q = query.lower()
            items = [e for e in items if q in json.dumps(e, ensure_ascii=False).lower()]
        return items[-limit:]

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=400)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)


HUB = EventHub()


class StudioState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.run_mutex = threading.Lock()
        env_local = _setup_mod.load_env_local()
        self.config: dict[str, Any] = {
            "llm_model": os.environ.get("LLM_MODEL") or env_local.get("LLM_MODEL") or "qwen3.5-9b",
            "llm_base_url": os.environ.get("LLM_BASE_URL") or env_local.get("LLM_BASE_URL") or "http://127.0.0.1:8091/v1",
            "llm_api_key": os.environ.get("LLM_API_KEY") or env_local.get("LLM_API_KEY") or "",
            "kernel_url": os.environ.get("CEREBRUM_KERNEL_URL") or env_local.get("CEREBRUM_KERNEL_URL") or "http://127.0.0.1:8000",
            "max_parallel": int(os.environ.get("SD_MAX_PARALLEL", "4")),
            "no_think": os.environ.get("SD_NO_THINK", "1") == "1",
            "strict_json": os.environ.get("SD_STRICT_JSON", "0") == "1",
            "use_llm_plan": os.environ.get("SD_PLANNER_LLM", "0") == "1",
        }
        self.running = False
        self.last_run: dict[str, Any] | None = None
        self.download_state: dict[str, Any] = {"status": "idle", "pct": 0.0, "repo": "", "source": "", "message": ""}
        self.download_cancel = False
        self.run_history: deque[dict[str, Any]] = deque(maxlen=20)

    def public_config(self) -> dict[str, Any]:
        cfg = dict(self.config)
        key = cfg.pop("llm_api_key", "")
        cfg["has_api_key"] = bool(key)
        cfg["api_key_masked"] = (key[:4] + "…" + key[-3:]) if len(key) > 8 else ("***" if key else "")
        return cfg


STATE = StudioState()


class ConfigUpdate(BaseModel):
    llm_model: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    kernel_url: str | None = None
    max_parallel: int | None = Field(default=None, ge=1, le=16)
    no_think: bool | None = None
    strict_json: bool | None = None
    use_llm_plan: bool | None = None
    save_env_local: bool = False


class DownloadRequest(BaseModel):
    model: str = "qwen3.5-9b-w4a16"
    source: str = "modelscope"
    target_dir: str = ""
    token: str = ""
    dry_run: bool = False


class RunRequest(BaseModel):
    question: str = "服务从昨晚开始很慢，偶尔 502，帮我查一下"
    scenario: str = "composed"
    mode: str = "replay_mock"
    max_parallel: int = Field(default=4, ge=1, le=8)
    compare: bool = False
    use_llm_plan: bool = False
    log_since: str = "5m"
    timeout: float = 120.0
    sim_delay_ms: int = Field(default=240, ge=0, le=3000)


class ProbeRequest(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    kernel_url: str = ""
    timeout: float = 10.0


class SessionCreateRequest(BaseModel):
    title: str = "新诊断会话"
    scenario: str = "composed"
    mode: str = "replay_mock"


class ChatTurnRequest(BaseModel):
    text: str
    scenario: str | None = None
    mode: str | None = None
    compare: bool = False
    use_llm_plan: bool = False
    max_parallel: int = Field(default=4, ge=1, le=8)
    sim_delay_ms: int = Field(default=200, ge=0, le=3000)
    force_intent: str | None = None  # optional: diagnose|followup|compare|patch


class ApplyPatchRequest(BaseModel):
    path: str


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _relative_intervals(events: list[dict]) -> list[dict[str, Any]]:
    run_ev = select_run(events)
    ints = [item for item in task_intervals(run_ev) if item.end is not None]
    if not ints:
        return []
    t0 = min(item.start for item in ints)
    return [
        {
            "task": item.task,
            "start_ms": round((item.start - t0) * 1000.0, 2),
            "end_ms": round((item.end - t0) * 1000.0, 2),
            "duration_ms": round(max(0.0, (item.end - item.start) * 1000.0), 2),
            "state": item.state,
            "deps": list(item.deps),
        }
        for item in ints
    ]


def _load_archived_benchmarks() -> dict[str, Any]:
    live_direct = _read_json(REPO_ROOT / "runs" / "sysdoctor-live-direct" / "benchmark.json")
    live_bench = _read_json(REPO_ROOT / "runs" / "sysdoctor-live-bench" / "benchmark.json")
    matrix = _read_json(REPO_ROOT / "runs" / "scenario-matrix" / "matrix.json")

    def build_compare(bench_dir: Path) -> dict[str, Any] | None:
        s_path = bench_dir / "serial1.jsonl"
        p_path = bench_dir / "parallel1.jsonl"
        if not (s_path.exists() and p_path.exists()):
            return None
        try:
            s_ev = load_trace(str(s_path))
            p_ev = load_trace(str(p_path))
            return {
                "efficiency": analyze_efficiency(s_ev, p_ev),
                "serial_tasks": _relative_intervals(s_ev),
                "parallel_tasks": _relative_intervals(p_ev),
            }
        except Exception:
            return None

    return {
        "live_direct": live_direct,
        "live_direct_timeline": build_compare(REPO_ROOT / "runs" / "sysdoctor-live-direct"),
        "live_bench": live_bench,
        "live_bench_timeline": build_compare(REPO_ROOT / "runs" / "sysdoctor-live-bench"),
        "matrix": matrix,
        "single_vs_multi": {
            "rows": [
                {"name": "Single-Agent (Full)", "avg_s": None, "status": "超限失败 (13,509 / 8,192 tokens)", "correct_pct": 0, "coverage_pct": 0},
                {"name": "Single-Agent (Anomalies)", "avg_s": 6.49, "status": "漏检 log:t1", "correct_pct": 0, "coverage_pct": 75},
                {"name": "Multi-Agent Serial", "avg_s": 1.14, "status": "正确完成", "correct_pct": 100, "coverage_pct": 100},
                {"name": "Multi-Agent Parallel", "avg_s": 0.54, "status": "最优 · 2.09× 加速", "correct_pct": 100, "coverage_pct": 100},
            ],
        },
        "note": "归档 GPU 基准基于 Qwen3-8B-GPTQ-Int4（Tesla T4 16GB）实测；默认部署配置已升级至 Qwen3.5-9B，迁移至目标 GPU 后可一键重跑刷新。",
    }


def _enrich_diffs(board: dict, question: str, scenario: str, include_aios_cfg: bool = False) -> list[dict[str, Any]]:
    """生成带证据溯源的建议补丁；检测到 demo-svc CLOSE_WAIT 泄露时附带代码修复 Diff。"""
    diffs = diff_engine.generate_remediation_diffs(board, question, scenario=scenario, config=STATE.public_config())
    net_findings = (board.get("t_network") or {}).get("findings") or []
    res_findings = (board.get("t_resource") or {}).get("findings") or []
    has_close_wait = any("close_wait" in str(f.get("detail", "")).lower() for f in net_findings)
    has_demo_svc = any("demo-svc" in str(f.get("detail", "")).lower() or "demo-svc" in str(f.get("title", "")).lower() for f in (net_findings + res_findings))

    if has_close_wait and has_demo_svc:
        before_code = (
            "held = []\n"
            "def accept_loop():\n"
            "    while True:\n"
            "        try:\n"
            "            conn, _ = listener.accept()\n"
            "            held.append(conn)\n"
            "        except OSError:\n"
            "            return\n"
        )
        after_code = (
            "def accept_loop():\n"
            "    while True:\n"
            "        try:\n"
            "            conn, _ = listener.accept()\n"
            "            with conn:\n"
            "                conn.settimeout(5.0)\n"
            "                conn.recv(1024)\n"
            "        except OSError:\n"
            "            continue\n"
        )
        diffs.insert(
            0,
            diff_engine.build_unified_diff(
                "app/demo_svc.py",
                before_code,
                after_code,
                summary="修复 demo-svc 未关闭 socket 导致的 CLOSE_WAIT 连接泄露（sysctl 无法清理已泄露 fd）",
                risk="confirm",
                language="python",
            ),
        )

    if include_aios_cfg:
        cfg_path = REPO_ROOT / "config" / "aios.config.yaml"
        if cfg_path.exists():
            before_cfg = cfg_path.read_text(encoding="utf-8")
            after_cfg = before_cfg.replace("max_workers: 8", "max_workers: 4  # 匹配 4 路并行 Analyst 波次峰值")
            if after_cfg != before_cfg:
                diffs.append(
                    diff_engine.build_unified_diff(
                        "config/aios.config.yaml",
                        before_cfg,
                        after_cfg,
                        summary="按实测峰值并发 4 收紧 agent_factory.max_workers，降低单卡 T4 线程切换开销",
                        risk="confirm",
                        language="yaml",
                    )
                )
    return diffs


def _count_anomalies_in_fixture(fixture_dir: Path, sub: str) -> int:
    p = fixture_dir / f"{sub}.json"
    if not p.exists():
        return 0
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return min(len(data.get("anomalies") or []), 8)
    except Exception:
        return 0


def _make_replay_mock_fn(fixture_dir: Path, delay_ms: int, bus_emit):
    counts = {
        "resource_analyst": _count_anomalies_in_fixture(fixture_dir, "resource"),
        "storage_analyst": _count_anomalies_in_fixture(fixture_dir, "disk"),
        "network_analyst": _count_anomalies_in_fixture(fixture_dir, "net"),
        "log_analyst": _count_anomalies_in_fixture(fixture_dir, "log"),
    }
    think_map = {
        "planner": "识别用户症状，拆解为 cpu_mem / disk / network / log 四个无依赖并行子任务，并固定后续 Diagnoser → Reviewer → Reporter 汇合链路。",
        "resource_analyst": "仅核对探针标注的异常进程 CPU、RSS 与重启次数，输出顺序化 severity。",
        "storage_analyst": "仅核对挂载点空间与 inode 阈值，输出顺序化 severity。",
        "network_analyst": "核对监听端口与 CLOSE_WAIT / TIME_WAIT 连接堆积，输出 severity。",
        "log_analyst": "检查压缩日志模板出现频率与服务来源，输出 severity。",
        "diagnoser": "通过硬实体证据图归并共享 pid/unit/port 与挂载点嵌套路径的跨域证据。",
    }

    def fake_chat_json(agent, system, user, model_cls, **kwargs):
        started = time.perf_counter()
        model_label = f"{STATE.config['llm_model']} (回放模拟)"
        prompt_est = llm._estimate_tokens(system + user)
        bus_emit(
            "llm_call_start",
            agent=agent,
            model=model_label,
            schema=getattr(model_cls, "__name__", str(model_cls)),
            prefix_hash=llm._prefix_hash(system),
            prompt_tokens_est=prompt_est,
            temperature=kwargs.get("temperature", 0.0),
            max_tokens=kwargs.get("max_tokens", 120),
            strict=False,
            simulated=True,
        )
        if delay_ms > 0:
            jitter = {"resource_analyst": 1.08, "storage_analyst": 0.92, "network_analyst": 0.98, "log_analyst": 1.02}.get(agent, 0.7)
            time.sleep((delay_ms * jitter) / 1000.0)

        if model_cls is Plan:
            out = Plan(
                subtasks=[
                    Subtask(id="t_resource", capability="cpu_mem", focus="排查高 CPU / 内存 / 重启异常进程", depends_on=[]),
                    Subtask(id="t_disk", capability="disk", focus="排查高占用挂载点与 inode 压力", depends_on=[]),
                    Subtask(id="t_network", capability="network", focus="排查异常端口与 CLOSE_WAIT 积压", depends_on=[]),
                    Subtask(id="t_log", capability="log", focus="排查近期高频错误日志模板", depends_on=[]),
                ]
            )
        elif model_cls is SeverityReport:
            out = SeverityReport(severities=["high"] * counts.get(agent, 0))
        elif model_cls is CompactDiagnosis:
            out = CompactDiagnosis(
                rc=[CompactRootCause(s="", f=["t_resource#0", "t_disk#0", "t_network#0", "t_log#0"], c=0.85)]
            )
        elif model_cls is Review:
            out = Review(verdict="approve", issues=[])
        else:
            raise TypeError(f"回放模拟不支持 schema: {model_cls!r}")

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        comp_est = llm._estimate_tokens(json.dumps(out.model_dump(by_alias=True), ensure_ascii=False))
        bus_emit(
            "llm_call_end",
            agent=agent,
            model=model_label,
            schema=getattr(model_cls, "__name__", str(model_cls)),
            prefix_hash=llm._prefix_hash(system),
            ok=True,
            retries_used=0,
            latency_ms=round(elapsed_ms, 2),
            prompt_tokens_est=prompt_est,
            completion_tokens_est=comp_est,
            tps_est=round(comp_tokens_safe(comp_est, elapsed_ms), 1),
            think_preview=think_map.get(agent, "执行结构化契约推理。"),
            parsed=out.model_dump(by_alias=True),
            simulated=True,
        )
        return out

    return fake_chat_json


def comp_tokens_safe(comp_est: int, elapsed_ms: float) -> float:
    return comp_est / max(elapsed_ms / 1000.0, 0.001)


def _run_once_internal(
    *,
    run_id: str,
    tag: str,
    req: RunRequest,
    scenario: dict[str, Any],
    max_parallel: int,
    publish_live: bool = True,
    extra_callback=None,
) -> dict[str, Any]:
    out_dir = STUDIO_RUNS_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / f"{tag}.jsonl"
    if trace_path.exists():
        trace_path.unlink()

    fixture_dir = Path(scenario["fixture"])
    probe_available = Path(probe_client.BIN).exists()
    replay_dir = str(fixture_dir) if (req.mode == "replay_mock" or not probe_available) else None

    def on_event(ev: dict[str, Any]) -> None:
        ev_copy = {**ev, "run_id": run_id, "tag": tag}
        if extra_callback is not None:
            extra_callback(ev_copy)
        if publish_live:
            src = (
                "llm"
                if ev.get("ev", "").startswith("llm_")
                else ("probe" if ev.get("ev") in ("probe_done", "guard_check", "probe_cache_hit") else "bus")
            )
            HUB.publish("trace", ev_copy, source=src)

    def emit_mock_llm(ev_kind: str, **kw) -> None:
        on_event({"ts": time.time(), "ev": ev_kind, **kw})

    originals = None
    with STATE.run_mutex:
        try:
            if req.mode == "replay_mock":
                originals = {
                    base: base.chat_json,
                    planner_entry: planner_entry.chat_json,
                    diagnoser_entry: diagnoser_entry.chat_json,
                }
                fake = _make_replay_mock_fn(fixture_dir, req.sim_delay_ms, emit_mock_llm)
                for mod in originals:
                    mod.chat_json = fake
            else:
                llm.configure(
                    kernel_url=STATE.config["kernel_url"],
                    model_name=STATE.config["llm_model"],
                    no_think=STATE.config["no_think"],
                    strict_json=STATE.config["strict_json"],
                    max_parallel=max_parallel,
                )

            res = run_sysdoctor(
                req.question or scenario["question"],
                trace_path=str(trace_path),
                max_parallel=max_parallel,
                timeout=req.timeout,
                log_since=req.log_since,
                on_event=on_event,
                use_llm_plan=req.use_llm_plan,
                replay_dir=replay_dir,
            )
        finally:
            if originals is not None:
                for mod, orig in originals.items():
                    mod.chat_json = orig

    events = load_trace(str(trace_path))
    reqs = [r.__dict__ for r in check_requirements(events, min_parallel=min(4, max_parallel))]
    board = _read_json(Path(res["board_path"])) or {}
    if scenario.get("health"):
        checks = [{"ok": ok, "text": txt} for ok, txt in audit_health(board)]
    else:
        checks = [{"ok": ok, "text": txt} for ok, txt in audit(board, set(scenario.get("expect") or []))]

    return {
        "tag": tag,
        "max_parallel": max_parallel,
        "status": res["status"],
        "partial": res["partial"],
        "error": res["error"],
        "probe_mode": "replay" if replay_dir else "live",
        "metrics": res.get("metrics") or analyze_trace(events),
        "requirements": reqs,
        "correctness": checks,
        "board": board,
        "report_md": (res.get("report") or {}).get("markdown", ""),
        "report_summary": (res.get("report") or {}).get("summary", ""),
        "intervals": _relative_intervals(events),
        "events": select_run(events),
    }


def _format_diagnosis_prose(primary: dict[str, Any], diffs: list[dict[str, Any]], eff: dict[str, Any] | None, simulated: bool) -> str:
    board = primary.get("board") or {}
    diag = board.get("t_diag") or {}
    causes = diag.get("root_causes") or []
    observations = diag.get("observations") or []
    actions = diag.get("actions") or []
    dur_ms = (primary.get("metrics") or {}).get("duration_ms", 0.0)
    peak = (primary.get("metrics") or {}).get("peak_parallel", 1)

    lines: list[str] = []
    if diag.get("healthy") and not causes:
        lines.append("### 巡检结论：主机状态健康")
        lines.append("")
        lines.append("四个领域（资源 / 磁盘 / 网络 / 日志）均未发现超出阈值的异常项。系统未编造根因或修复补丁。")
    elif causes:
        lines.append(f"### 诊断结论：{primary.get('report_summary') or causes[0].get('summary', '已定位根因')}")
        lines.append("")
        lines.append(f"已完成 **8 类智能体协作诊断**（峰值并发 **{peak}**，耗时 **{dur_ms:.0f} ms**{' · 回放模拟' if simulated else ''}）：")
        lines.append("")
        for rc in causes:
            refs = "、".join(f"`{r}`" for r in (rc.get("findings") or []))
            lines.append(f"- **{rc.get('id', 'rc')}**（置信度 `{rc.get('confidence', 0):.2f}`）：{rc.get('summary', '')}  \n  支撑发现：{refs}")
    else:
        lines.append(f"### 诊断状态：{primary.get('status')}")
        if primary.get("error"):
            lines.append(f"错误：{primary['error']}")

    if observations:
        lines.append("")
        lines.append("**其他单域观察（未升级为主根因）：**")
        for ob in observations:
            refs = "、".join(f"`{r}`" for r in (ob.get("findings") or []))
            lines.append(f"- {ob.get('summary', '')}（{refs}）")

    if actions:
        lines.append("")
        lines.append("**建议核对命令（只读展示，尚未执行）：**")
        for act in actions[:5]:
            risk = act.get("risk", "unverified")
            lines.append(f"- `{act.get('cmd', '')}` — {act.get('purpose', '')}（风险：`{risk}`）")

    if eff:
        lines.append("")
        tag = "模拟对照，非真实 GPU 性能" if simulated else "真实测量"
        lines.append(
            f"> **串/并行 A/B 对比（{tag}）**：串行 `{eff['serial_ms'] / 1000:.2f}s` → 并行 `{eff['parallel_ms'] / 1000:.2f}s`，"
            f"加速比 **`{eff['speedup']:.2f}×`**，总时间减少 **`-{eff['time_reduction_pct']:.1f}%`**（赛题要求 ≥ 20%）。"
        )

    if diffs:
        lines.append("")
        lines.append(f"已基于探针证据生成 **{len(diffs)} 个建议变更补丁**（仅预览，未修改宿主机；可点击下方变更卡片查看 Diff 或写入沙盒 `.coagent/sandbox/`）。")

    return "\n".join(lines)


def _trace_event_to_step(ev: dict[str, Any]) -> dict[str, Any] | None:
    kind = ev.get("ev")
    step_id = uuid.uuid4().hex[:8]
    if kind == "plan_mode":
        return {
            "id": step_id,
            "agent": "planner",
            "kind": "plan",
            "title": f"任务拆解完成（{ev.get('tasks', 4)} 路并行 · {ev.get('mode', '')}）",
            "status": "done",
            "latency_ms": 0,
            "detail": "",
            "think": "",
            "data": ev,
            "simulated": False,
        }
    if kind == "assign":
        return {
            "id": step_id,
            "agent": ev.get("agent", "planner"),
            "kind": "assign",
            "title": f"分派 `{ev.get('task')}` → {ev.get('agent')} ({ev.get('capability')})",
            "status": "running",
            "latency_ms": None,
            "detail": "",
            "think": "",
            "data": ev,
            "simulated": False,
        }
    if kind == "probe_done":
        err = ev.get("error", "")
        return {
            "id": step_id,
            "agent": ev.get("name", "probe"),
            "kind": "tool",
            "title": f"sysprobe {ev.get('sub')} · {ev.get('items', 0)} 项 / {ev.get('anomalies', 0)} 异常{' (回放)' if ev.get('replay') else ''}",
            "status": "done" if ev.get("ok") else "failed",
            "latency_ms": ev.get("latency_ms"),
            "detail": err,
            "think": "",
            "data": ev,
            "simulated": False,
        }
    if kind == "llm_call_end":
        return {
            "id": step_id,
            "agent": ev.get("agent", "llm"),
            "kind": "llm",
            "title": f"推理 {ev.get('schema', '')} · in {ev.get('prompt_tokens_est', 0)} / out {ev.get('completion_tokens_est', 0)} tok · {ev.get('tps_est', 0)} tok/s",
            "status": "done" if ev.get("ok") else "failed",
            "latency_ms": ev.get("latency_ms"),
            "detail": json.dumps(ev.get("parsed"), ensure_ascii=False) if ev.get("parsed") is not None else (ev.get("error") or ""),
            "think": ev.get("think_preview", ""),
            "data": ev,
            "simulated": bool(ev.get("simulated")),
        }
    if kind == "diag_mode":
        return {
            "id": step_id,
            "agent": "diagnoser",
            "kind": "diagnose",
            "title": f"根因分析模式：{ev.get('mode', '')}",
            "status": "done",
            "latency_ms": 0,
            "detail": "",
            "think": "",
            "data": ev,
            "simulated": False,
        }
    if kind == "guard_check":
        lvl = ev.get("level", "unknown")
        label = "unverified" if lvl == "error" else lvl
        return {
            "id": step_id,
            "agent": "reviewer",
            "kind": "guard",
            "title": f"安全守卫 [{label}] `{ev.get('cmd', '')}`",
            "status": "done" if lvl == "safe" else ("failed" if lvl == "deny" else "warn"),
            "latency_ms": 0,
            "detail": ev.get("reason", ""),
            "think": "",
            "data": ev,
            "simulated": False,
        }
    if kind == "msg" and ev.get("frm") == "reviewer" and ev.get("to") == "diagnoser":
        return {
            "id": step_id,
            "agent": "reviewer",
            "kind": "handoff",
            "title": f"双向交互：reviewer → diagnoser ({ev.get('kind')})",
            "status": "done",
            "latency_ms": 0,
            "detail": "",
            "think": "",
            "data": ev,
            "simulated": False,
        }
    return None


def _build_vllm_command(model_id: str, gpu: str) -> dict[str, Any]:
    catalog = _dl_mod.load_catalog().get("models") or []
    entry = next((m for m in catalog if m["id"] == model_id), catalog[0] if catalog else {})
    served = entry.get("served_name", "qwen3.5-9b")
    repo = entry.get("hf_repo", "RedHatAI/Qwen3.5-9B-quantized.w4a16")
    local_dir = f".coagent/models/{_dl_mod.slugify_repo(entry.get('ms_repo') or repo)}"

    if gpu == "t4":
        extra = ["--dtype half", "--gpu-memory-utilization 0.85", "--max-model-len 8192", "--max-num-seqs 8", "--max-num-batched-tokens 4096"]
        env_prefix = "VLLM_ATTENTION_BACKEND=TRITON_ATTN "
    elif gpu == "l4":
        extra = ["--dtype auto", "--gpu-memory-utilization 0.88", "--max-model-len 16384", "--max-num-seqs 16", "--max-num-batched-tokens 8192"]
        env_prefix = ""
    else:
        extra = ["--dtype auto", "--gpu-memory-utilization 0.90", "--max-model-len 32768", "--max-num-seqs 32", "--max-num-batched-tokens 16384"]
        env_prefix = ""

    flags = [f for f in (entry.get("vllm_flags") or []) if not f.startswith("--dtype")]
    cmd = (
        f"{env_prefix}vllm serve {local_dir} \\\n"
        f"  --served-model-name {served} \\\n"
        f"  --host 127.0.0.1 --port 8091 \\\n"
        + " \\\n".join(f"  {f}" for f in (extra + flags))
    )
    return {"model": entry, "gpu": gpu, "command": cmd, "served_name": served}


app = FastAPI(title="CoAgentOS Studio", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/overview")
def api_overview():
    return {
        "scenarios": list(SCENARIO_CATALOG.values()),
        "config": STATE.public_config(),
        "running": STATE.running,
        "sessions": STORE.list_sessions(),
        "last_run_summary": (
            {
                "run_id": STATE.last_run["run_id"],
                "mode": STATE.last_run["mode"],
                "scenario": STATE.last_run["scenario"],
                "simulated": STATE.last_run["simulated"],
                "created_at": STATE.last_run["created_at"],
                "status": STATE.last_run["primary"]["status"],
            }
            if STATE.last_run
            else None
        ),
        "archived": _load_archived_benchmarks(),
        "download": STATE.download_state,
    }


# ── Multi-turn Codex Cloud Sessions ──────────────────────────────────────────

@app.get("/api/sessions")
def api_list_sessions():
    return {"items": STORE.list_sessions()}


@app.post("/api/sessions")
def api_create_session(req: SessionCreateRequest):
    sess = STORE.create_session(title=req.title, scenario=req.scenario, mode=req.mode)
    return sess


@app.get("/api/sessions/{session_id}")
def api_get_session(session_id: str):
    sess = STORE.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return sess


@app.delete("/api/sessions/{session_id}")
def api_delete_session(session_id: str):
    if not STORE.delete_session(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"ok": True}


@app.post("/api/sessions/{session_id}/apply-patch")
def api_apply_patch(session_id: str, req: ApplyPatchRequest):
    sess = STORE.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    diffs = list(sess.get("latest_diffs") or [])
    target = next((d for d in diffs if d.get("path") == req.path), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"未找到补丁: {req.path}")
    try:
        applied = diff_engine.apply_patch_to_sandbox(SANDBOX_DIR, target)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    target["applied"] = True
    target["applied_at"] = applied["applied_at"]
    STORE.update_session(session_id, latest_diffs=diffs)
    HUB.publish("log", {"message": f"已将补丁安全写入沙盒：{applied['path']}"}, source="system")
    return {"ok": True, **applied, "diffs": diffs}


@app.post("/api/sessions/{session_id}/chat")
async def api_chat_turn(session_id: str, req: ChatTurnRequest):
    sess = STORE.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="输入内容不能为空")

    scenario_id = req.scenario or sess.get("scenario") or "composed"
    if scenario_id not in SCENARIO_CATALOG:
        scenario_id = "composed"
    mode = req.mode or sess.get("mode") or "replay_mock"
    scenario = SCENARIO_CATALOG[scenario_id]

    has_prior = bool(sess.get("latest_board"))
    intent = req.force_intent or session_mod.classify_user_intent(text, has_prior)
    if req.compare:
        intent = "compare"

    user_msg = STORE.append_message(
        session_id,
        {"role": "user", "kind": intent, "content": text, "simulated": mode == "replay_mock"},
    )
    if len(sess.get("messages") or []) == 0 or sess.get("title") == "新诊断会话":
        STORE.update_session(session_id, title=text[:28], scenario=scenario_id, mode=mode, status="running")
    else:
        STORE.update_session(session_id, scenario=scenario_id, mode=mode, status="running")

    q_out: queue.Queue = queue.Queue()
    SENTINEL = object()

    def push(ev_type: str, payload: dict[str, Any], *, simulated: bool = (mode == "replay_mock")) -> None:
        frame = {
            "id": uuid.uuid4().hex[:10],
            "ts": time.time(),
            "type": ev_type,
            "session_id": session_id,
            "simulated": simulated,
            "llm_mode": mode,
            "payload": payload,
        }
        q_out.put(frame)

    def worker() -> None:
        started = time.perf_counter()
        assistant_msg_id = f"msg-{uuid.uuid4().hex[:10]}"
        steps_acc: list[dict[str, Any]] = []
        thinks_acc: list[str] = []
        try:
            push("user_msg", {"message": user_msg})
            push("assistant_start", {"id": assistant_msg_id, "intent": intent, "scenario": scenario_id, "mode": mode})

            if intent in ("diagnose", "compare"):
                run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
                run_req = RunRequest(
                    question=text,
                    scenario=scenario_id,
                    mode=mode,
                    max_parallel=req.max_parallel,
                    compare=(intent == "compare" or req.compare),
                    use_llm_plan=req.use_llm_plan,
                    sim_delay_ms=req.sim_delay_ms,
                )

                def on_trace(ev: dict[str, Any]) -> None:
                    step = _trace_event_to_step(ev)
                    if step:
                        steps_acc.append(step)
                        push("step_update", {"step": step, "raw": ev})
                    if ev.get("ev") == "llm_call_end" and ev.get("think_preview"):
                        thinks_acc.append(f"[{ev.get('agent')}] {ev['think_preview']}")
                        push("thinking_done", {"agent": ev.get("agent"), "text": ev["think_preview"]})

                primary = _run_once_internal(
                    run_id=run_id,
                    tag="parallel" if req.max_parallel > 1 else "serial",
                    req=run_req,
                    scenario=scenario,
                    max_parallel=req.max_parallel,
                    publish_live=True,
                    extra_callback=on_trace,
                )
                serial_run = None
                efficiency = None
                if run_req.compare:
                    push("step_update", {"step": {"id": uuid.uuid4().hex[:8], "agent": "benchmark", "kind": "compare", "title": "正在运行串行基线 (max_parallel=1) 以计算 A/B 加速比…", "status": "running", "latency_ms": None, "detail": "", "think": "", "data": {}, "simulated": mode == "replay_mock"}})
                    serial_run = _run_once_internal(
                        run_id=run_id,
                        tag="serial_cmp",
                        req=run_req,
                        scenario=scenario,
                        max_parallel=1,
                        publish_live=False,
                    )
                    efficiency = analyze_efficiency(serial_run["events"], primary["events"])

                diffs = _enrich_diffs(primary["board"], text, scenario_id, include_aios_cfg=False)
                for d in diffs:
                    push("file_diff", {"diff": d})

                bundle = {
                    "run_id": run_id,
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "mode": mode,
                    "simulated": mode == "replay_mock",
                    "scenario": scenario_id,
                    "scenario_label": scenario["label"],
                    "question": text,
                    "compare": run_req.compare,
                    "primary": primary,
                    "serial": serial_run,
                    "efficiency": efficiency,
                }
                with STATE.lock:
                    STATE.last_run = bundle
                    STATE.run_history.appendleft({
                        "run_id": run_id,
                        "created_at": bundle["created_at"],
                        "mode": mode,
                        "simulated": bundle["simulated"],
                        "scenario": scenario_id,
                        "status": primary["status"],
                        "duration_ms": primary["metrics"].get("duration_ms", 0),
                        "peak_parallel": primary["metrics"].get("peak_parallel", 0),
                        "speedup": efficiency.get("speedup") if efficiency else None,
                    })
                (STUDIO_RUNS_DIR / run_id / "bundle.json").write_text(
                    json.dumps(bundle, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                prose = _format_diagnosis_prose(primary, diffs, efficiency, mode == "replay_mock")
                suggestions = (
                    ["解释为什么会出现 502", "查看修复补丁 diff", "运行串/并行对比"]
                    if not (primary["board"].get("t_diag") or {}).get("healthy")
                    else ["为什么没有发现异常？", "运行串/并行对比"]
                )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                assistant_msg = STORE.append_message(
                    session_id,
                    {
                        "id": assistant_msg_id,
                        "role": "assistant",
                        "kind": intent,
                        "content": prose,
                        "thinking": "\n".join(thinks_acc) or "完成并发采集、实体关联与确定性安全审查。",
                        "steps": steps_acc,
                        "diffs": diffs,
                        "suggestions": suggestions,
                        "simulated": mode == "replay_mock",
                        "meta": {
                            "run_id": run_id,
                            "duration_ms": round(primary["metrics"].get("duration_ms", elapsed_ms), 1),
                            "peak_parallel": primary["metrics"].get("peak_parallel", 1),
                            "speedup": round(efficiency["speedup"], 2) if efficiency else None,
                            "reduction_pct": round(efficiency["time_reduction_pct"], 1) if efficiency else None,
                            "audit_pass": sum(1 for c in primary["correctness"] if c["ok"]),
                            "audit_total": len(primary["correctness"]),
                            "model": STATE.config["llm_model"],
                        },
                    },
                )
                STORE.update_session(
                    session_id,
                    status="done" if primary["status"] == "ok" else "error",
                    last_bundle_id=run_id,
                    latest_board=primary["board"],
                    latest_diffs=diffs,
                    latest_report_md=primary["report_md"],
                    latest_efficiency=efficiency,
                )
                push("assistant_msg", {"message": assistant_msg, "bundle": bundle})
                HUB.publish("run_state", {"state": "finished", "run_id": run_id, "bundle": bundle}, source="system")
                push("turn_done", {"status": primary["status"], "ok": primary["status"] == "ok", "duration_ms": round(elapsed_ms, 1)})

            elif intent == "patch":
                cur = STORE.get_session(session_id) or {}
                board = cur.get("latest_board") or {}
                if not board:
                    content = "当前会话还没有诊断黑板数据。请先输入一个故障现象（如「服务从昨晚开始很慢，偶尔 502」），我再基于真实证据生成修复补丁 Diff。"
                    diffs = []
                    thinking = "缺少前置诊断黑板，不凭空编造配置文件或补丁。"
                    suggestions = ["服务从昨晚开始很慢，偶尔 502，帮我查一下"]
                else:
                    include_aios = any(k in text.lower() for k in ("aios", "config.yaml", "worker", "并发配置", "调优"))
                    diffs = _enrich_diffs(board, text, scenario_id, include_aios_cfg=include_aios)
                    for d in diffs:
                        push("file_diff", {"diff": d})
                    step = {
                        "id": uuid.uuid4().hex[:8],
                        "agent": "reviewer",
                        "kind": "patch",
                        "title": f"已生成 {len(diffs)} 个带证据溯源的建议补丁（已拦截 deny 命令）",
                        "status": "done",
                        "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                        "detail": "",
                        "think": "",
                        "data": {"count": len(diffs)},
                        "simulated": mode == "replay_mock",
                    }
                    steps_acc.append(step)
                    push("step_update", {"step": step})
                    if diffs:
                        content = "### 已生成建议变更补丁（仅预览，未修改宿主机）\n\n" + "\n".join(
                            f"- `{d['path']}`（`+{d['added']} -{d['removed']}` · 风险 `{d['risk']}`）：{d['summary']}"
                            for d in diffs
                        ) + "\n\n点击右侧 **变更 Diff** 面板可逐行审查并安全写入 `.coagent/sandbox/`。"
                    else:
                        content = "当前诊断为健康状态，无需生成任何修改补丁。"
                    thinking = "仅根据黑板真实探针字段与 Reviewer 安全分级构建 unified diff；不输出未验证或高危命令。"
                    suggestions = ["这些命令安全吗？", "解释根因与跨域关联", "运行串/并行对比"]
                assistant_msg = STORE.append_message(
                    session_id,
                    {
                        "id": assistant_msg_id,
                        "role": "assistant",
                        "kind": "patch",
                        "content": content,
                        "thinking": thinking,
                        "steps": steps_acc,
                        "diffs": diffs,
                        "suggestions": suggestions,
                        "simulated": mode == "replay_mock",
                        "meta": {"model": STATE.config["llm_model"]},
                    },
                )
                STORE.update_session(session_id, status="done", latest_diffs=diffs or cur.get("latest_diffs") or [])
                push("assistant_msg", {"message": assistant_msg})
                push("turn_done", {"status": "ok", "ok": True, "duration_ms": round((time.perf_counter() - started) * 1000.0, 1)})

            else:  # followup
                cur = STORE.get_session(session_id) or {}
                board = cur.get("latest_board") or {}
                report_md = cur.get("latest_report_md") or ""
                diffs = cur.get("latest_diffs") or []
                efficiency = cur.get("latest_efficiency")

                if mode == "live_aios" and board:
                    sys_prompt = session_mod.build_followup_system_prompt(board, report_md, diffs)
                    hist_msgs = [{"role": "system", "content": sys_prompt}]
                    for m in (cur.get("messages") or [])[-8:]:
                        if m.get("role") in ("user", "assistant") and m.get("content"):
                            hist_msgs.append({"role": m["role"], "content": str(m["content"])[:2000]})
                    llm.configure(kernel_url=STATE.config["kernel_url"], model_name=STATE.config["llm_model"])
                    think_txt, answer_txt = llm.chat_messages("assistant", hist_msgs, temperature=0.2, max_tokens=800)
                    if think_txt:
                        push("thinking_done", {"agent": "assistant", "text": think_txt})
                    res = {
                        "content": answer_txt,
                        "thinking": think_txt or "基于黑板证据回答追问。",
                        "steps": [{
                            "id": uuid.uuid4().hex[:8],
                            "agent": "assistant",
                            "kind": "llm",
                            "title": f"经 AIOS 内核多轮对话 ({STATE.config['llm_model']})",
                            "status": "done",
                            "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                            "detail": "",
                            "think": think_txt,
                            "data": {},
                            "simulated": False,
                        }],
                        "diffs": [],
                        "suggestions": ["查看修复补丁 diff", "运行串/并行对比"],
                        "simulated": False,
                        "meta": {"model": STATE.config["llm_model"]},
                    }
                else:
                    res = session_mod.answer_followup_offline(
                        text, board, report_md, diffs, scenario=scenario_id, efficiency=efficiency
                    )
                    for s in res.get("steps") or []:
                        push("step_update", {"step": s})
                    if res.get("thinking"):
                        push("thinking_done", {"agent": "diagnoser", "text": res["thinking"]})

                assistant_msg = STORE.append_message(
                    session_id,
                    {
                        "id": assistant_msg_id,
                        "role": "assistant",
                        "kind": "followup",
                        "content": res["content"],
                        "thinking": res.get("thinking", ""),
                        "steps": res.get("steps") or [],
                        "diffs": res.get("diffs") or [],
                        "suggestions": res.get("suggestions") or [],
                        "simulated": bool(res.get("simulated", mode == "replay_mock")),
                        "meta": res.get("meta") or {},
                    },
                )
                STORE.update_session(session_id, status="done")
                push("assistant_msg", {"message": assistant_msg})
                push("turn_done", {"status": "ok", "ok": True, "duration_ms": round((time.perf_counter() - started) * 1000.0, 1)})
        except Exception as exc:
            STORE.update_session(session_id, status="error")
            err_msg = STORE.append_message(
                session_id,
                {
                    "id": assistant_msg_id,
                    "role": "assistant",
                    "kind": intent,
                    "content": f"执行失败：`{exc}`",
                    "thinking": "",
                    "steps": steps_acc,
                    "simulated": mode == "replay_mock",
                    "meta": {"error": str(exc)[:300]},
                },
            )
            push("assistant_msg", {"message": err_msg})
            push("turn_done", {"status": "failed", "ok": False, "error": str(exc)[:300]})
        finally:
            q_out.put(SENTINEL)

    threading.Thread(target=worker, daemon=True, name=f"ChatTurn-{session_id[:8]}").start()

    async def stream_gen():
        while True:
            try:
                item = q_out.get_nowait()
                if item is SENTINEL:
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
            except queue.Empty:
                await asyncio.sleep(0.05)

    return StreamingResponse(
        stream_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Workspace & Sandbox File Viewer ──────────────────────────────────────────

@app.get("/api/sandbox")
def api_sandbox():
    return {"files": diff_engine.list_sandbox_files(SANDBOX_DIR), "sandbox_dir": str(SANDBOX_DIR)}


@app.get("/api/workspace-file")
def api_workspace_file(path: str = Query(...)):
    try:
        data = diff_engine.read_workspace_file(REPO_ROOT, path)
        if data.get("content"):
            data["content"] = _strip_ansi(data["content"])
        return data
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ── Env / Models / Config / Legacy Studio Endpoints ──────────────────────────

@app.get("/api/env")
def api_env():
    return _check_env.collect_report()


@app.post("/api/setup/init-cache")
def api_init_cache():
    paths = _dl_mod.configure_local_caches()
    HUB.publish("log", {"message": "已初始化本地隔离缓存目录（不写入系统盘）", "paths": paths}, source="system")
    return {"ok": True, "paths": paths}


@app.get("/api/models")
def api_models():
    catalog = _dl_mod.load_catalog()
    env_report = _check_env.collect_report()
    return {
        "catalog": catalog,
        "local_models": env_report["models"],
        "models_dir": env_report["models_dir"],
        "download": STATE.download_state,
    }


@app.get("/api/vllm-command")
def api_vllm_command(model_id: str = Query("qwen3.5-9b-w4a16"), gpu: str = Query("t4")):
    return _build_vllm_command(model_id, gpu)


@app.post("/api/models/download")
def api_models_download(req: DownloadRequest):
    with STATE.lock:
        if STATE.download_state.get("status") == "downloading":
            raise HTTPException(status_code=409, detail="已有模型下载任务正在进行中")
        STATE.download_cancel = False
        STATE.download_state = {
            "status": "downloading",
            "pct": 0.0,
            "repo": req.model,
            "source": req.source,
            "message": "正在解析仓库文件列表...",
            "downloaded_mb": 0.0,
            "total_mb": 0.0,
            "speed_mb_s": 0.0,
        }

    def worker():
        def on_dl_event(ev: dict[str, Any]) -> None:
            with STATE.lock:
                STATE.download_state.update(
                    {k: v for k, v in ev.items() if k in ("repo", "source", "target", "file", "downloaded_mb", "total_mb", "pct", "speed_mb_s", "message")}
                )
            HUB.publish("download", ev, source="download", level="error" if ev.get("ev") == "error" else "info")

        res = _dl_mod.download_model(
            req.model,
            source=req.source,
            target_dir=req.target_dir or None,
            token=req.token,
            dry_run=req.dry_run,
            callback=on_dl_event,
            cancel_check=lambda: STATE.download_cancel,
        )
        with STATE.lock:
            STATE.download_state["status"] = res.get("status", "error")
            if res.get("error"):
                STATE.download_state["message"] = res["error"]
            elif res.get("status") == "done":
                STATE.download_state["pct"] = 100.0
                STATE.download_state["message"] = f"下载完成：{res.get('target', '')}"
            elif res.get("status") == "dry_run":
                STATE.download_state["message"] = f"预检完成：{res.get('file_count', 0)} 个文件，共 {res.get('total_gb', 0)} GB"
        HUB.publish("download", {"ev": "state", **STATE.download_state}, source="download")

    threading.Thread(target=worker, daemon=True, name="ModelDownload").start()
    return {"accepted": True, "state": STATE.download_state}


@app.post("/api/models/cancel")
def api_models_cancel():
    with STATE.lock:
        STATE.download_cancel = True
    return {"ok": True}


@app.get("/api/config")
def api_get_config():
    return STATE.public_config()


@app.post("/api/config")
def api_update_config(req: ConfigUpdate):
    with STATE.lock:
        for field in ("llm_model", "llm_base_url", "kernel_url", "max_parallel", "no_think", "strict_json", "use_llm_plan"):
            val = getattr(req, field)
            if val is not None:
                STATE.config[field] = val
        if req.llm_api_key is not None and req.llm_api_key != "":
            STATE.config["llm_api_key"] = req.llm_api_key
        llm.configure(
            kernel_url=STATE.config["kernel_url"],
            model_name=STATE.config["llm_model"],
            no_think=STATE.config["no_think"],
            strict_json=STATE.config["strict_json"],
            max_parallel=STATE.config["max_parallel"],
        )

    if req.save_env_local:
        env_path = REPO_ROOT / ".env.local"
        lines = [
            f"LLM_MODEL={STATE.config['llm_model']}",
            f"LLM_BASE_URL={STATE.config['llm_base_url']}",
            f"LLM_API_KEY={STATE.config['llm_api_key']}",
            f"CEREBRUM_KERNEL_URL={STATE.config['kernel_url']}",
            f"SD_MAX_PARALLEL={STATE.config['max_parallel']}",
            f"SD_NO_THINK={'1' if STATE.config['no_think'] else '0'}",
            f"SD_STRICT_JSON={'1' if STATE.config['strict_json'] else '0'}",
            f"SD_PLANNER_LLM={'1' if STATE.config['use_llm_plan'] else '0'}",
        ]
        env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    HUB.publish("log", {"message": "已更新运行时配置", "model": STATE.config["llm_model"]}, source="system")
    return STATE.public_config()


@app.post("/api/config/render")
def api_render_config():
    out = _setup_mod.render_aios_config(
        model=STATE.config["llm_model"],
        base_url=STATE.config["llm_base_url"],
        api_key=STATE.config["llm_api_key"] or "sk-local",
    )
    HUB.publish("log", {"message": f"已渲染 AIOS 配置: {out}"}, source="system")
    return {"ok": True, "path": str(out)}


@app.post("/api/probe")
def api_probe(req: ProbeRequest):
    base_url = (req.base_url or STATE.config["llm_base_url"]).strip()
    api_key = req.api_key or STATE.config["llm_api_key"]
    model = (req.model or STATE.config["llm_model"]).strip()
    kernel_url = (req.kernel_url or STATE.config["kernel_url"]).strip()

    results: list[ProbeResult] = []
    if base_url:
        results += probe_openai_endpoint(base_url, api_key, model, timeout=req.timeout)
    else:
        results.append(ProbeResult("端点检查", SKIP, "未配置 base_url"))

    if kernel_url:
        k_res = probe_kernel(kernel_url, timeout=req.timeout)
        results += k_res
        if any(r.status == "FAIL" for r in k_res):
            results.append(ProbeResult("项目 LLM 层（/query）", SKIP, "内核不可用，跳过"))
        else:
            llm.configure(kernel_url=kernel_url, model_name=model)
            results.append(probe_llm_layer(llm.chat_text, timeout=min(req.timeout, 30.0)))
    else:
        results.append(ProbeResult("内核检查", SKIP, "未配置 kernel_url"))

    comparison = compare_latency(
        first_latency(results, "端点对话调用"),
        first_latency(results, "项目 LLM 层（/query）"),
    )
    payload = {
        "results": [r.to_dict() for r in results],
        "comparison": comparison,
        "all_ok": all(r.ok for r in results),
    }
    HUB.publish("log", {"message": f"链路体检完成：{comparison}", "all_ok": payload["all_ok"]}, source="system")
    return payload


@app.post("/api/run")
def api_run(req: RunRequest):
    if req.scenario not in SCENARIO_CATALOG:
        raise HTTPException(status_code=400, detail=f"未知场景: {req.scenario}")
    with STATE.lock:
        if STATE.running:
            raise HTTPException(status_code=409, detail="已有诊断任务正在运行")
        STATE.running = True

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    scenario = SCENARIO_CATALOG[req.scenario]
    HUB.publish("run_state", {"state": "started", "run_id": run_id, "mode": req.mode, "scenario": req.scenario, "compare": req.compare, "simulated": req.mode == "replay_mock"}, source="system")

    def worker():
        try:
            primary = _run_once_internal(run_id=run_id, tag="parallel" if req.max_parallel > 1 else "serial", req=req, scenario=scenario, max_parallel=req.max_parallel, publish_live=True)
            serial_run = None
            efficiency = None
            if req.compare:
                serial_run = _run_once_internal(run_id=run_id, tag="serial_cmp", req=req, scenario=scenario, max_parallel=1, publish_live=False)
                efficiency = analyze_efficiency(serial_run["events"], primary["events"])

            bundle = {
                "run_id": run_id,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "mode": req.mode,
                "simulated": req.mode == "replay_mock",
                "scenario": req.scenario,
                "scenario_label": scenario["label"],
                "question": req.question or scenario["question"],
                "compare": req.compare,
                "primary": primary,
                "serial": serial_run,
                "efficiency": efficiency,
            }
            with STATE.lock:
                STATE.last_run = bundle
                STATE.run_history.appendleft({
                    "run_id": run_id,
                    "created_at": bundle["created_at"],
                    "mode": req.mode,
                    "simulated": bundle["simulated"],
                    "scenario": req.scenario,
                    "status": primary["status"],
                    "duration_ms": primary["metrics"].get("duration_ms", 0),
                    "peak_parallel": primary["metrics"].get("peak_parallel", 0),
                    "speedup": efficiency.get("speedup") if efficiency else None,
                })
            (STUDIO_RUNS_DIR / run_id / "bundle.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
            HUB.publish("run_state", {"state": "finished", "run_id": run_id, "bundle": bundle}, source="system")
        except Exception as exc:
            HUB.publish("run_state", {"state": "error", "run_id": run_id, "error": str(exc)}, source="system", level="error")
        finally:
            with STATE.lock:
                STATE.running = False

    threading.Thread(target=worker, daemon=True, name=f"StudioRun-{run_id}").start()
    return {"accepted": True, "run_id": run_id}


@app.get("/api/runs")
def api_runs():
    return {"running": STATE.running, "history": list(STATE.run_history), "last_run": STATE.last_run}


@app.get("/api/runs/{run_id}")
def api_get_run(run_id: str):
    if STATE.last_run and STATE.last_run["run_id"] == run_id:
        return STATE.last_run
    bundle = _read_json(STUDIO_RUNS_DIR / run_id / "bundle.json")
    if bundle is not None:
        return bundle
    raise HTTPException(status_code=404, detail="未找到对应运行记录")


@app.get("/api/logs")
def api_logs(limit: int = Query(200, ge=1, le=1000), source: str = Query("all"), q: str = Query("")):
    return {"items": HUB.recent(limit=limit, source=source, query=q)}


@app.get("/api/events")
async def api_events():
    sub = HUB.subscribe()

    async def gen():
        try:
            yield f"data: {json.dumps({'channel': 'hello', 'ts': time.time(), 'data': {'running': STATE.running}}, ensure_ascii=False)}\n\n"
            idle = 0.0
            while True:
                try:
                    item = sub.get_nowait()
                    idle = 0.0
                    yield f"id: {item['id']}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    await asyncio.sleep(0.15)
                    idle += 0.15
                    if idle >= 15.0:
                        idle = 0.0
                        yield ": keepalive\n\n"
        finally:
            HUB.unsubscribe(sub)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
