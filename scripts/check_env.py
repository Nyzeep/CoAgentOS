#!/usr/bin/env python3
"""Cross-platform one-click environment checker for CoAgentOS / SysDoctor."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
COAGENT_DIR = REPO_ROOT / ".coagent"
MODELS_DIR = COAGENT_DIR / "models"
CATALOG_PATH = Path(__file__).resolve().parent / "model_catalog.json"


def _run_cmd(cmd: list[str], timeout: float = 5.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode == 0, out
    except Exception as exc:
        return False, str(exc)


def _check_gpu() -> dict[str, Any]:
    if not shutil.which("nvidia-smi"):
        return {
            "available": False,
            "gpus": [],
            "cuda_version": "",
            "note": "未检测到 NVIDIA GPU（调试与离线回放无需 GPU，真机推理请迁移至 GPU 平台）",
        }
    ok, out = _run_cmd(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total,memory.free,driver_version,compute_cap",
            "--format=csv,noheader,nounits",
        ]
    )
    gpus = []
    if ok and out:
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 5:
                gpus.append(
                    {
                        "name": parts[0],
                        "memory_total_mb": int(float(parts[1])),
                        "memory_free_mb": int(float(parts[2])),
                        "driver": parts[3],
                        "compute_cap": parts[4],
                    }
                )
    cuda_version = ""
    ok_hdr, hdr = _run_cmd(["nvidia-smi"])
    if ok_hdr and "CUDA Version:" in hdr:
        cuda_version = hdr.split("CUDA Version:", 1)[1].split()[0].strip()
    return {
        "available": bool(gpus),
        "gpus": gpus,
        "cuda_version": cuda_version,
        "note": f"检测到 {len(gpus)} 张 GPU" if gpus else "nvidia-smi 返回空列表",
    }


def _check_packages() -> dict[str, dict[str, Any]]:
    pkgs = [
        ("pydantic", "pydantic", True),
        ("requests", "requests", True),
        ("pyyaml", "yaml", True),
        ("fastapi", "fastapi", False),
        ("uvicorn", "uvicorn", False),
        ("pytest", "pytest", False),
        ("huggingface_hub", "huggingface_hub", False),
        ("modelscope", "modelscope", False),
        ("vllm", "vllm", False),
    ]
    result = {}
    for label, mod_name, required in pkgs:
        try:
            mod = __import__(mod_name)
            result[label] = {
                "installed": True,
                "version": str(getattr(mod, "__version__", "ok")),
                "required": required,
            }
        except Exception:
            result[label] = {"installed": False, "version": "", "required": required}
    return result


def _scan_models() -> list[dict[str, Any]]:
    found = []
    search_dirs = [MODELS_DIR, REPO_ROOT / ".coagent-models"]
    env_dir = os.environ.get("COAGENT_MODELS_DIR")
    if env_dir:
        search_dirs.append(Path(env_dir))

    seen: set[Path] = set()
    for base in search_dirs:
        if not base.exists():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir() or entry in seen:
                continue
            seen.add(entry)
            cfg = entry / "config.json"
            manifest = entry / ".coagent_manifest.json"
            weights = list(entry.glob("*.safetensors")) + list(entry.glob("*.bin")) + list(entry.glob("*.gguf"))
            size_bytes = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
            if cfg.exists() or manifest.exists() or weights:
                meta = {}
                if manifest.exists():
                    try:
                        meta = json.loads(manifest.read_text(encoding="utf-8"))
                    except Exception:
                        meta = {}
                found.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "ready": cfg.exists() and bool(weights),
                        "has_config": cfg.exists(),
                        "weight_files": len(weights),
                        "size_gb": round(size_bytes / (1024**3), 2),
                        "source": meta.get("source", "local"),
                        "repo": meta.get("repo", ""),
                    }
                )
    return found


def _check_http(url: str, timeout: float = 1.5) -> dict[str, Any]:
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return {"online": 200 <= resp.status < 300, "status": resp.status}
    except urllib.error.HTTPError as exc:
        return {"online": False, "status": exc.code, "error": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"online": False, "status": 0, "error": type(exc).__name__}


def _check_disk(path: Path) -> dict[str, Any]:
    usage = shutil.disk_usage(path)
    return {
        "path": str(path),
        "total_gb": round(usage.total / (1024**3), 1),
        "free_gb": round(usage.free / (1024**3), 1),
        "used_pct": round((usage.used / usage.total) * 100, 1) if usage.total else 0.0,
    }


def collect_report() -> dict[str, Any]:
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_aios_ok = (3, 10) <= sys.version_info[:2] < (3, 12)

    aios_dir = REPO_ROOT / "AIOS"
    cerebrum_dir = REPO_ROOT / "Cerebrum"
    aios_cfg = aios_dir / "aios" / "config" / "config.yaml"
    aios_tpl = REPO_ROOT / "config" / "aios.config.yaml"
    env_local = REPO_ROOT / ".env.local"
    sysprobe_bin = Path(
        os.environ.get(
            "SYSPROBE_BIN",
            str(REPO_ROOT / "sysprobe-rs" / "target" / "release" / ("sysprobe.exe" if os.name == "nt" else "sysprobe")),
        )
    )
    venv_path = REPO_ROOT / ".venv"
    coagent_venv = COAGENT_DIR / "venv"

    kernel_url = os.environ.get("CEREBRUM_KERNEL_URL", "http://127.0.0.1:8000").rstrip("/")
    llm_base = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8091/v1").rstrip("/")
    hive_url = os.environ.get("HIVE_GATEWAY_URL", "http://127.0.0.1:8100").rstrip("/")

    packages = _check_packages()
    gpu = _check_gpu()
    disk = _check_disk(REPO_ROOT)
    models = _scan_models()

    cache_root = COAGENT_DIR / "cache"
    checks = [
        {
            "id": "python",
            "label": "Python 版本",
            "status": "PASS" if py_aios_ok else "WARN",
            "detail": f"{py_ver}（{'符合 AIOS 3.10/3.11 要求' if py_aios_ok else 'AIOS 建议 3.10/3.11'}）",
            "hint": "" if py_aios_ok else "使用 uv venv --python 3.11 创建隔离环境",
        },
        {
            "id": "uv",
            "label": "uv 包管理器",
            "status": "PASS" if shutil.which("uv") else "WARN",
            "detail": shutil.which("uv") or "未安装（仅影响 uv sync）",
            "hint": "" if shutil.which("uv") else "pip install uv 或参考 https://docs.astral.sh/uv/",
        },
        {
            "id": "venv",
            "label": "工作区隔离环境",
            "status": "PASS" if (venv_path.exists() or coagent_venv.exists()) else "WARN",
            "detail": str(venv_path if venv_path.exists() else coagent_venv if coagent_venv.exists() else "未创建"),
            "hint": "" if (venv_path.exists() or coagent_venv.exists()) else "运行 python scripts/setup_env.py --mode studio",
        },
        {
            "id": "disk",
            "label": "工作区磁盘空间",
            "status": "PASS" if disk["free_gb"] >= 20 else ("WARN" if disk["free_gb"] >= 5 else "FAIL"),
            "detail": f"可用 {disk['free_gb']} GB / 总计 {disk['total_gb']} GB（缓存与模型默认存放于 .coagent/）",
            "hint": "" if disk["free_gb"] >= 20 else "下载 Qwen3.5-9B W4A16 建议预留 ≥15 GB 空间",
        },
        {
            "id": "gpu",
            "label": "GPU / CUDA 环境",
            "status": "PASS" if gpu["available"] else "SKIP",
            "detail": (
                f"{gpu['gpus'][0]['name']} · {gpu['gpus'][0]['memory_total_mb']} MB"
                + (f" · CUDA {gpu['cuda_version']}" if gpu["cuda_version"] else "")
                if gpu["available"]
                else gpu["note"]
            ),
            "hint": "" if gpu["available"] else "可在无 GPU 环境使用回放/离线演示模式调试，录制真机性能时切换至 GPU 机器",
        },
        {
            "id": "sysprobe",
            "label": "Rust 探针 sysprobe",
            "status": "PASS" if sysprobe_bin.exists() else "WARN",
            "detail": str(sysprobe_bin) if sysprobe_bin.exists() else "未编译（Linux 真机实时采集需要；回放模式无需编译）",
            "hint": "" if sysprobe_bin.exists() else "Linux 下执行 cd sysprobe-rs && cargo build --release --locked",
        },
        {
            "id": "aios_source",
            "label": "AIOS 内核与 Cerebrum SDK",
            "status": "PASS" if (aios_dir.exists() and cerebrum_dir.exists()) else "FAIL",
            "detail": f"AIOS={'OK' if aios_dir.exists() else '缺失'}, Cerebrum={'OK' if cerebrum_dir.exists() else '缺失'}",
            "hint": "",
        },
        {
            "id": "aios_config",
            "label": "AIOS 配置渲染",
            "status": "PASS" if aios_cfg.exists() else "WARN",
            "detail": str(aios_cfg) if aios_cfg.exists() else f"未生成（模板 {aios_tpl.name} 就绪）",
            "hint": "" if aios_cfg.exists() else "在 Studio「模型与部署」页面一键渲染，或执行 scripts/setup_env.py --render-config",
        },
        {
            "id": "models",
            "label": "本地模型权重",
            "status": "PASS" if any(m["ready"] for m in models) else "WARN",
            "detail": (
                f"已就绪 {sum(1 for m in models if m['ready'])} 个：{', '.join(m['name'] for m in models if m['ready'])}"
                if any(m["ready"] for m in models)
                else f"未下载到本地（目录：{MODELS_DIR}）"
            ),
            "hint": "" if any(m["ready"] for m in models) else "在 Studio「模型与部署」一键从魔搭 ModelScope 或 Hugging Face 下载",
        },
        {
            "id": "core_deps",
            "label": "核心 Python 依赖",
            "status": "PASS" if all(packages[k]["installed"] for k in ("pydantic", "requests", "pyyaml")) else "FAIL",
            "detail": ", ".join(f"{k}={v['version'] or '缺失'}" for k, v in packages.items() if k in ("pydantic", "requests", "pyyaml", "fastapi", "uvicorn", "pytest")),
            "hint": "" if all(packages[k]["installed"] for k in ("pydantic", "requests", "pyyaml")) else "运行 python scripts/setup_env.py --mode studio",
        },
    ]

    return {
        "os": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "python": py_ver,
        "python_executable": sys.executable,
        "repo_root": str(REPO_ROOT),
        "coagent_dir": str(COAGENT_DIR),
        "cache_root": str(cache_root),
        "models_dir": str(MODELS_DIR),
        "env_local_exists": env_local.exists(),
        "has_cargo": bool(shutil.which("cargo")),
        "has_node": bool(shutil.which("node")),
        "gpu": gpu,
        "disk": disk,
        "packages": packages,
        "models": models,
        "services": {
            "llm_endpoint": {"url": f"{llm_base}/models", **_check_http(f"{llm_base}/models")},
            "aios_kernel": {"url": f"{kernel_url}/status", **_check_http(f"{kernel_url}/status")},
            "hive_gateway": {"url": f"{hive_url}/metrics", **_check_http(f"{hive_url}/metrics")},
        },
        "checks": checks,
        "summary": {
            "pass": sum(1 for c in checks if c["status"] == "PASS"),
            "warn": sum(1 for c in checks if c["status"] == "WARN"),
            "fail": sum(1 for c in checks if c["status"] == "FAIL"),
            "skip": sum(1 for c in checks if c["status"] == "SKIP"),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="CoAgentOS 一键环境检测")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args()

    report = collect_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["summary"]["fail"] == 0 else 1

    print(f"CoAgentOS 环境检测 · {report['os']} ({report['machine']})")
    print(f"仓库根目录: {report['repo_root']}")
    print(f"隔离目录:   {report['coagent_dir']} (所有缓存与模型均不写入系统盘)")
    print("-" * 64)
    for item in report["checks"]:
        print(f"[{item['status']:<4}] {item['label']}: {item['detail']}")
        if item["hint"] and item["status"] in ("WARN", "FAIL"):
            print(f"       ↳ {item['hint']}")
    print("-" * 64)
    s = report["summary"]
    print(f"汇总: PASS={s['pass']} WARN={s['warn']} FAIL={s['fail']} SKIP={s['skip']}")
    return 0 if s["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
