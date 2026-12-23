#!/usr/bin/env python3
"""One-click isolated dependency setup and AIOS config renderer.

All caches and virtualenvs are confined to the workspace directory (`.coagent/`
or `.venv/`) so nothing leaks onto the system drive (C: on Windows).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COAGENT_DIR = REPO_ROOT / ".coagent"
CACHE_DIR = COAGENT_DIR / "cache"
TEMPLATE_PATH = REPO_ROOT / "config" / "aios.config.yaml"
TARGET_CONFIG = REPO_ROOT / "AIOS" / "aios" / "config" / "config.yaml"
ENV_LOCAL = REPO_ROOT / ".env.local"


def local_env() -> dict[str, str]:
    env = os.environ.copy()
    for key, rel in (
        ("UV_CACHE_DIR", "uv"),
        ("PIP_CACHE_DIR", "pip"),
        ("HF_HOME", "huggingface"),
        ("MODELSCOPE_CACHE", "modelscope"),
    ):
        d = CACHE_DIR / rel
        d.mkdir(parents=True, exist_ok=True)
        env[key] = str(d)
    return env


def load_env_local() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_LOCAL.exists():
        return values
    for line in ENV_LOCAL.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def render_aios_config(
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    storage_dir: str | None = None,
) -> Path:
    """Render config/aios.config.yaml -> AIOS/aios/config/config.yaml safely."""
    env_vals = load_env_local()
    llm_model = model or os.environ.get("LLM_MODEL") or env_vals.get("LLM_MODEL") or "qwen3.5-9b"
    llm_base = base_url or os.environ.get("LLM_BASE_URL") or env_vals.get("LLM_BASE_URL") or "http://127.0.0.1:8091/v1"
    llm_key = api_key if api_key is not None else (os.environ.get("LLM_API_KEY") or env_vals.get("LLM_API_KEY") or "sk-local")

    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "LLM_MODEL": llm_model,
        "LLM_BASE_URL": llm_base,
        "LLM_API_KEY": llm_key,
    }
    rendered = re.sub(
        r"\$\{(LLM_MODEL|LLM_BASE_URL|LLM_API_KEY)\}",
        lambda m: replacements[m.group(1)],
        text,
    )
    if storage_dir:
        rendered = rendered.replace('root_dir: "/opt/hf-cache/aios-root"', f'root_dir: "{storage_dir}"')
    elif os.name == "nt":
        win_root = str((COAGENT_DIR / "aios-root").resolve()).replace("\\", "/")
        rendered = rendered.replace('root_dir: "/opt/hf-cache/aios-root"', f'root_dir: "{win_root}"')

    TARGET_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    TARGET_CONFIG.write_text(rendered, encoding="utf-8")
    return TARGET_CONFIG


def _write_windows_ascii_pth(venv_dir: Path) -> None:
    """Work around CPython 3.11 GBK site.py bug when workspace path contains CJK."""
    sp = venv_dir / "Lib" / "site-packages"
    if not sp.exists():
        return
    for pth in sp.glob("_editable_impl_*.pth"):
        pth.unlink(missing_ok=True)
    line = (
        "import os, sys; "
        "[sys.path.insert(0, os.path.abspath(os.path.join(sys.prefix, '..', '..', p))) "
        "for p in ('Cerebrum', 'hive', 'sysdoctor')]\n"
    )
    (sp / "_coagent_paths.pth").write_bytes(line.encode("ascii"))


def install_studio(env: dict[str, str]) -> int:
    uv = shutil.which("uv")
    venv_dir = COAGENT_DIR / "venv"
    py_bin = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if uv:
        if not py_bin.exists():
            subprocess.run([uv, "venv", str(venv_dir), "--python", "3.11"], env=env, check=True)
        subprocess.run(
            [uv, "pip", "install", "--python", str(py_bin), "pydantic>=2.7.0", "requests", "PyYAML", "fastapi", "uvicorn", "pytest"],
            env=env,
            check=True,
        )
        subprocess.run(
            [uv, "pip", "install", "--python", str(py_bin), "--no-deps", "-e", "sysdoctor", "-e", "hive"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
        )
    else:
        if not py_bin.exists():
            subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], env=env, check=True)
        subprocess.run(
            [str(py_bin), "-m", "pip", "install", "pydantic>=2.7.0", "requests", "PyYAML", "fastapi", "uvicorn", "pytest"],
            env=env,
            check=True,
        )
        subprocess.run(
            [str(py_bin), "-m", "pip", "install", "--no-deps", "-e", "sysdoctor", "-e", "hive"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
        )
    if os.name == "nt":
        _write_windows_ascii_pth(venv_dir)
    print(f"[OK] Studio 隔离环境已就绪: {py_bin}")
    return 0


def install_full(env: dict[str, str]) -> int:
    uv = shutil.which("uv")
    if not uv:
        print("[FAIL] full 模式需要 uv，请先安装 uv：https://docs.astral.sh/uv/", file=sys.stderr)
        return 1
    subprocess.run([uv, "sync"], cwd=REPO_ROOT, env=env, check=True)
    if shutil.which("cargo"):
        subprocess.run(
            ["cargo", "build", "--release", "--locked"],
            cwd=REPO_ROOT / "sysprobe-rs",
            env=env,
            check=True,
        )
        print("[OK] sysprobe-rs 已编译")
    else:
        print("[WARN] 未检测到 cargo，跳过 sysprobe-rs 编译（离线回放不受影响）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CoAgentOS 一键依赖配置与 AIOS 模板渲染")
    parser.add_argument("--mode", choices=["studio", "full"], default="studio", help="studio=轻量调试/UI，full=完整 AIOS 环境")
    parser.add_argument("--render-config", action="store_true", help="渲染 AIOS/aios/config/config.yaml")
    parser.add_argument("--model", default="", help="覆盖 LLM_MODEL")
    parser.add_argument("--base-url", default="", help="覆盖 LLM_BASE_URL")
    parser.add_argument("--api-key", default=None, help="覆盖 LLM_API_KEY")
    parser.add_argument("--storage-dir", default="", help="覆盖 AIOS 存储目录")
    args = parser.parse_args()

    env = local_env()
    if args.render_config:
        out = render_aios_config(
            model=args.model or None,
            base_url=args.base_url or None,
            api_key=args.api_key,
            storage_dir=args.storage_dir or None,
        )
        print(f"[OK] 已渲染 AIOS 配置: {out}")
        return 0

    code = install_studio(env) if args.mode == "studio" else install_full(env)
    if code == 0 and not TARGET_CONFIG.exists():
        out = render_aios_config(
            model=args.model or None,
            base_url=args.base_url or None,
            api_key=args.api_key,
            storage_dir=args.storage_dir or None,
        )
        print(f"[OK] 已生成默认 AIOS 配置: {out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
