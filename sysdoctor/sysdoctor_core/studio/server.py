"""CoAgentOS Studio FastAPI 后端：SSE 实时事件流、运行台、性能对比、模型下载与环境体检。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import queue
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

SYSDOCTOR_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = SYSDOCTOR_ROOT.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STUDIO_RUNS_DIR = REPO_ROOT / ".coagent" / "runs"
STUDIO_RUNS_DIR.mkdir(parents=True, exist_ok=True)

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
from sysdoctor_core.trace_eval import (  # noqa: E402
    analyze_efficiency,
    analyze_trace,
    check_requirements,
    load_trace,
    select_run,
    task_intervals,
)
from tools.sysprobe import client as probe_client  # noqa: E402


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

SCENARIO_CATALOG: dict[str, dict[str, Any]] = {
    "composed": {
        "id": "composed",
        "label": "组合故障（CPU + 满盘 + CLOSE_WAIT + 日志）",
        "question": "服务从昨晚开始很慢，偶尔 502，帮我查一下",
        "fixture": str(REPO_ROOT / "runs" / "live-fixture"),
        "expect": ["proc:9005", "disk:/tmp/sysdoctor-composed-fault/mnt", "port:18080", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "resource-log": {
        "id": "resource-log",
        "label": "CPU 忙循环 + 错误日志",
        "question": "主机响应缓慢，部分请求超时，排查进程与日志",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "resource-log"),
        "expect": ["proc:20200", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "disk-log": {
        "id": "disk-log",
        "label": "挂载点写满 + 错误日志",
        "question": "业务报错无法写入文件，检查磁盘与日志",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "disk-log"),
        "expect": ["disk:/tmp/sysdoctor-composed-fault/mnt", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "network-log": {
        "id": "network-log",
        "label": "CLOSE_WAIT 积压 + 错误日志",
        "question": "接口偶发 502，检查网络端口与错误日志",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "network-log"),
        "expect": ["port:18080", "log:t1"],
        "health": False,
        "badge": "真实录制",
    },
    "normal": {
        "id": "normal",
        "label": "健康主机（负对照）",
        "question": "做一次健康巡检，确认有没有明显异常",
        "fixture": str(REPO_ROOT / "runs" / "scenario-fixtures" / "normal"),
        "expect": [],
        "health": True,
        "badge": "负对照",
    },
    "offline-unit": {
        "id": "offline-unit",
        "label": "最小单元测试夹具",
        "question": "服务从昨晚开始很慢，偶尔 502，帮我查一下",
        "fixture": str(SYSDOCTOR_ROOT / "tests" / "fixtures" / "sysprobe"),
        "expect": ["disk:/var", "log:t1"],
        "health": False,
        "badge": "轻量夹具",
    },
}


class EventHub:
    """进程内线程安全事件中心：环形日志缓存 + 多客户端 SSE 队列。"""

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
    mode: str = "replay_mock"  # replay_mock | live_aios
    max_parallel: int = Field(default=4, ge=1, le=8)
    compare: bool = False
    use_llm_plan: bool = False
    log_since: str = "5m"
    timeout: float = 120.0
    sim_delay_ms: int = Field(default=260, ge=0, le=3000)


class ProbeRequest(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    kernel_url: str = ""
    timeout: float = 10.0


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _load_archived_benchmarks() -> dict[str, Any]:
    live_direct = _read_json(REPO_ROOT / "runs" / "sysdoctor-live-direct" / "benchmark.json")
    live_bench = _read_json(REPO_ROOT / "runs" / "sysdoctor-live-bench" / "benchmark.json")
    matrix = _read_json(REPO_ROOT / "runs" / "scenario-matrix" / "matrix.json")
    single_md_path = REPO_ROOT / "runs" / "sysdoctor-live-single" / "single-vs-multi.md"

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
            "source_md": str(single_md_path.relative_to(REPO_ROOT)) if single_md_path.exists() else "",
            "rows": [
                {"name": "Single-Agent (Full)", "avg_s": None, "status": "超限失败 (13,509 / 8,192 tokens)", "correct_pct": 0, "coverage_pct": 0},
                {"name": "Single-Agent (Anomalies)", "avg_s": 6.49, "status": "漏检 log:t1", "correct_pct": 0, "coverage_pct": 75},
                {"name": "Multi-Agent Serial", "avg_s": 1.14, "status": "正确完成", "correct_pct": 100, "coverage_pct": 100},
                {"name": "Multi-Agent Parallel", "avg_s": 0.54, "status": "最优 · 2.09× 加速", "correct_pct": 100, "coverage_pct": 100},
            ],
        },
        "note": "归档 GPU 基准基于 Qwen3-8B-GPTQ-Int4（Tesla T4 16GB）实测；切换 Qwen3.5-9B 后需在目标 GPU 上重跑刷新。",
    }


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
        "planner": "解析用户症状「变慢/502」，拆解为 cpu_mem、disk、network、log 四个无依赖并行子任务，并固定后续 Diagnoser → Reviewer → Reporter 汇合链路。",
        "resource_analyst": "检查异常进程 CPU 占用与重启次数，仅输出 severity 枚举，不改写探针事实。",
        "storage_analyst": "核对挂载点空间与 inode 使用率阈值，仅输出顺序化 severity。",
        "network_analyst": "检查监听端口与 CLOSE_WAIT / TIME_WAIT 连接堆积，输出 severity。",
        "log_analyst": "核查压缩后高频错误模板，确认错误持续时间与所属服务，输出 severity。",
        "diagnoser": "基于上游 findings 与实体关联图归并共享 pid/unit/port 的跨域证据。",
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
        # 模拟端侧模型推理耗时，使并行波次在甘特图上真实可见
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
            n = counts.get(agent, 0)
            out = SeverityReport(severities=["high"] * n)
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
            tps_est=round(comp_est / max(elapsed_ms / 1000.0, 0.001), 1),
            think_preview=think_map.get(agent, "执行结构化契约推理。"),
            parsed=out.model_dump(by_alias=True),
            simulated=True,
        )
        return out

    return fake_chat_json


def _run_once_internal(
    *,
    run_id: str,
    tag: str,
    req: RunRequest,
    scenario: dict[str, Any],
    max_parallel: int,
    publish_live: bool = True,
) -> dict[str, Any]:
    out_dir = STUDIO_RUNS_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / f"{tag}.jsonl"
    if trace_path.exists():
        trace_path.unlink()

    fixture_dir = Path(scenario["fixture"])
    replay_dir = str(fixture_dir) if (req.mode == "replay_mock" or not Path(probe_client.BIN).exists()) else None

    active_events: list[dict[str, Any]] = []

    def on_event(ev: dict[str, Any]) -> None:
        ev_copy = {**ev, "run_id": run_id, "tag": tag}
        active_events.append(ev_copy)
        if publish_live:
            src = "llm" if ev.get("ev", "").startswith("llm_") else ("probe" if ev.get("ev") in ("probe_done", "guard_check", "probe_cache_hit") else "bus")
            HUB.publish("trace", ev_copy, source=src)

    def emit_mock_llm(ev_kind: str, **kw) -> None:
        on_event({"ts": time.time(), "ev": ev_kind, **kw})

    originals = None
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
        "metrics": res.get("metrics") or analyze_trace(events),
        "requirements": reqs,
        "correctness": checks,
        "board": board,
        "report_md": (res.get("report") or {}).get("markdown", ""),
        "report_summary": (res.get("report") or {}).get("summary", ""),
        "intervals": _relative_intervals(events),
        "events": select_run(events),
    }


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


app = FastAPI(title="CoAgentOS Studio", version="1.0.0")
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

    HUB.publish("log", {"message": "已更新运行时配置", "model": STATE.config["llm_model"], "kernel_url": STATE.config["kernel_url"]}, source="system")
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
    HUB.publish(
        "run_state",
        {
            "state": "started",
            "run_id": run_id,
            "mode": req.mode,
            "scenario": req.scenario,
            "compare": req.compare,
            "simulated": req.mode == "replay_mock",
        },
        source="system",
    )

    def worker():
        try:
            primary = _run_once_internal(
                run_id=run_id,
                tag="parallel" if req.max_parallel > 1 else "serial",
                req=req,
                scenario=scenario,
                max_parallel=req.max_parallel,
                publish_live=True,
            )
            serial_run = None
            efficiency = None
            if req.compare:
                serial_run = _run_once_internal(
                    run_id=run_id,
                    tag="serial_cmp",
                    req=req,
                    scenario=scenario,
                    max_parallel=1,
                    publish_live=False,
                )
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
                STATE.run_history.appendleft(
                    {
                        "run_id": run_id,
                        "created_at": bundle["created_at"],
                        "mode": req.mode,
                        "simulated": bundle["simulated"],
                        "scenario": req.scenario,
                        "status": primary["status"],
                        "duration_ms": primary["metrics"].get("duration_ms", 0),
                        "peak_parallel": primary["metrics"].get("peak_parallel", 0),
                        "speedup": efficiency.get("speedup") if efficiency else None,
                    }
                )
            (STUDIO_RUNS_DIR / run_id / "bundle.json").write_text(
                json.dumps(bundle, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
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
    return {
        "running": STATE.running,
        "history": list(STATE.run_history),
        "last_run": STATE.last_run,
    }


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
            while True:
                try:
                    item = sub.get_nowait()
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    await asyncio.sleep(0.12)
                    yield ": keepalive\n\n"
        finally:
            HUB.unsubscribe(sub)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
