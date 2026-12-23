#!/usr/bin/env python3
"""One-click isolated dependency setup and safe AIOS config renderer.

All caches and virtualenvs are confined to the workspace directory (`.coagent/`
or `.venv/`, overridable via `COAGENT_DIR`) so nothing leaks onto the system
drive (C: on Windows).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COAGENT_DIR = Path(os.environ.get("COAGENT_DIR") or (REPO_ROOT / ".coagent"))
CACHE_DIR = COAGENT_DIR / "cache"
TEMPLATE_PATH = REPO_ROOT / "config" / "aios.config.yaml"
TARGET_CONFIG = REPO_ROOT / "AIOS" / "aios" / "config" / "config.yaml"
ENV_LOCAL = REPO_ROOT / ".env.local"
DEFAULT_MODEL_SERVED = "qwen3-8b"


def local_env() -> dict[str, str]:
    """Return a subprocess environment with all caches and temp dirs under `.coagent/cache/`."""
    env = os.environ.copy()
    for key, rel in (
        ("UV_CACHE_DIR", "uv"),
        ("PIP_CACHE_DIR", "pip"),
        ("HF_HOME", "huggingface"),
        ("MODELSCOPE_CACHE", "modelscope"),
        ("XDG_CACHE_HOME", "xdg"),
        ("TRITON_CACHE_DIR", "triton"),
        ("VLLM_CACHE_ROOT", "vllm"),
        ("TMPDIR", "tmp"),
        ("TEMP", "tmp"),
        ("TMP", "tmp"),
    ):
        d = CACHE_DIR / rel
        d.mkdir(parents=True, exist_ok=True)
        env[key] = str(d)
    return env


def load_env_local(path: Path | None = None) -> dict[str, str]:
    """Parse `.env.local` key/value pairs without executing shell syntax."""
    target = path or ENV_LOCAL
    values: dict[str, str] = {}
    if not target.exists():
        return values
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            values[k] = v
    return values


def _yaml_quote(value: str) -> str:
    """Encode arbitrary string as a YAML 1.2 safe double-quoted scalar.

    JSON double-quoted strings are strictly valid YAML 1.2 scalars and escape
    quotes, backslashes, control chars, and newlines so values cannot inject keys.
    """
    return json.dumps(str(value), ensure_ascii=False)


def _atomic_write_secret(target: Path, content: str) -> None:
    """Atomically write config file and restrict permissions to 0600 on POSIX."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".aios_cfg_", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        if os.name != "nt":
            os.chmod(target, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def render_aios_config(
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    storage_dir: str | None = None,
) -> Path:
    """Render `config/aios.config.yaml` -> `AIOS/aios/config/config.yaml` safely.

    Uses JSON/YAML-safe double-quoting for substituted values and `root_dir`,
    writes atomically, and enforces `0600` permissions on POSIX.
    """
    env_vals = load_env_local()
    llm_model = model or os.environ.get("LLM_MODEL") or env_vals.get("LLM_MODEL") or DEFAULT_MODEL_SERVED
    llm_base = base_url or os.environ.get("LLM_BASE_URL") or env_vals.get("LLM_BASE_URL") or "http://127.0.0.1:8091/v1"
    llm_key = api_key if api_key is not None else (os.environ.get("LLM_API_KEY") or env_vals.get("LLM_API_KEY") or "sk-local")

    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "LLM_MODEL": str(llm_model),
        "LLM_BASE_URL": str(llm_base),
        "LLM_API_KEY": str(llm_key),
    }

    # 先替换带双引号的 "${VAR}"，避免产生双重引号；再兜底替换未加引号的 ${VAR}
    rendered = re.sub(
        r'"\$\{(LLM_MODEL|LLM_BASE_URL|LLM_API_KEY)\}"',
        lambda m: _yaml_quote(replacements[m.group(1)]),
        text,
    )
    rendered = re.sub(
        r"\$\{(LLM_MODEL|LLM_BASE_URL|LLM_API_KEY)\}",
        lambda m: _yaml_quote(replacements[m.group(1)]),
        rendered,
    )

    resolved_root: str | None = None
    if storage_dir:
        resolved_root = str(storage_dir).replace("\\", "/")
    elif os.name == "nt" or not Path("/opt/hf-cache").exists():
        resolved_root = str((COAGENT_DIR / "aios-root").resolve()).replace("\\", "/")

    if resolved_root is not None:
        rendered = re.sub(
            r'root_dir:\s*"/opt/hf-cache/aios-root"',
            lambda _m: f"root_dir: {_yaml_quote(resolved_root)}",
            rendered,
        )

    # 若当前环境安装了 PyYAML，做一次结构化校验防止意外生成非法 YAML
    try:
        import yaml  # type: ignore

        parsed = yaml.safe_load(rendered)
        if not isinstance(parsed, dict) or "llms" not in parsed:
            raise ValueError("渲染结果缺少 llms 配置段")
    except ImportError:
        pass

    _atomic_write_secret(TARGET_CONFIG, rendered)
    return TARGET_CONFIG


def _is_windows_apps_stub(path_str: str) -> bool:
    return "windowsapps" in path_str.lower()


def _probe_python_version(cmd: list[str]) -> tuple[tuple[int, int] | None, str]:
    """Return ((major, minor), executable_path) for a candidate Python command."""
    try:
        proc = subprocess.run(
            [*cmd, "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}|{sys.executable}')"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0 or "|" not in proc.stdout:
            return None, ""
        ver_s, exe = proc.stdout.strip().splitlines()[-1].split("|", 1)
        maj, minor = (int(p) for p in ver_s.split(".", 1))
        if _is_windows_apps_stub(exe):
            return None, ""
        return (maj, minor), exe
    except Exception:
        return None, ""


def _find_python_310_311() -> tuple[list[str] | None, str]:
    """Locate a non-WindowsApps Python 3.10 or 3.11 interpreter (rejecting 3.12+)."""
    candidates: list[list[str]] = []
    if not _is_windows_apps_stub(sys.executable):
        candidates.append([sys.executable])
    if os.name == "nt" and shutil.which("py"):
        candidates.extend([["py", "-3.11"], ["py", "-3.10"]])
    for name in ("python3.11", "python3.10", "python3", "python"):
        found = shutil.which(name)
        if found and not _is_windows_apps_stub(found):
            candidates.append([found])

    seen: set[str] = set()
    for cmd in candidates:
        key = " ".join(cmd)
        if key in seen:
            continue
        seen.add(key)
        ver, exe = _probe_python_version(cmd)
        if ver and (3, 10) <= ver < (3, 12):
            return cmd, f"{ver[0]}.{ver[1]} ({exe})"
    return None, ""


def _ensure_pip_in_venv(py_bin: Path, uv: str | None, env: dict[str, str]) -> None:
    """Guarantee `pip` is importable inside the target venv (required by Cerebrum)."""
    chk = subprocess.run([str(py_bin), "-c", "import pip"], capture_output=True, check=False)
    if chk.returncode == 0:
        return
    if uv:
        subprocess.run([uv, "pip", "install", "--python", str(py_bin), "pip"], env=env, check=True)
    else:
        subprocess.run([str(py_bin), "-m", "ensurepip", "--upgrade"], env=env, check=True)


def _write_windows_ascii_pth(venv_dir: Path) -> None:
    """Work around CPython 3.11 GBK site.py bug when workspace path contains CJK.

    Computes the real path from `venv_dir` to `REPO_ROOT` (instead of assuming a
    fixed `../..` depth), and encodes non-ASCII characters as ASCII escapes.
    """
    sp = venv_dir / "Lib" / "site-packages"
    if not sp.exists():
        return
    for pth in sp.glob("_editable_impl_*.pth"):
        pth.unlink(missing_ok=True)
    try:
        rel = os.path.relpath(REPO_ROOT, venv_dir)
        base_expr = f"os.path.join(sys.prefix, {rel!r})"
    except ValueError:
        # 跨盘符场景下无法计算相对路径，回退到 ASCII 转义的绝对路径
        base_expr = repr(str(REPO_ROOT.resolve()))
    line = (
        "import os, sys; "
        f"_r = os.path.abspath({base_expr}); "
        "[sys.path.insert(0, os.path.join(_r, p)) "
        "for p in ('Cerebrum', 'hive', 'sysdoctor') "
        "if os.path.isdir(os.path.join(_r, p))]\n"
    )
    (sp / "_coagent_paths.pth").write_bytes(line.encode("ascii", errors="backslashreplace"))


def install_studio(env: dict[str, str]) -> int:
    """Create/update `.coagent/venv` using Python 3.10/3.11 and install Studio dependencies."""
    uv = shutil.which("uv")
    venv_dir = COAGENT_DIR / "venv"
    py_bin = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    studio_pkgs = ["pip", "pydantic>=2.7.0", "requests", "PyYAML", "fastapi", "uvicorn", "pytest"]

    if py_bin.exists():
        ver, exe = _probe_python_version([str(py_bin)])
        if not ver or not ((3, 10) <= ver < (3, 12)):
            print(
                f"[FAIL] 现有虚拟环境 Python 版本不兼容 AIOS（检测到 {ver or '未知'}: {exe or py_bin}）。"
                f"请删除 {venv_dir} 后重新运行，以创建 Python 3.10/3.11 环境。",
                file=sys.stderr,
            )
            return 1
    else:
        py_cmd, py_desc = _find_python_310_311()
        if uv:
            target_py = py_desc.split(" ", 1)[1].strip("()") if py_desc else "3.11"
            try:
                subprocess.run([uv, "venv", str(venv_dir), "--python", target_py], env=env, check=True)
            except subprocess.CalledProcessError:
                if target_py != "3.10":
                    subprocess.run([uv, "venv", str(venv_dir), "--python", "3.10"], env=env, check=True)
                else:
                    raise
        else:
            if not py_cmd:
                print(
                    "[FAIL] 未找到可用的 Python 3.10/3.11 解释器（已拒绝 Python 3.12+ 与 WindowsApps 占位程序）。"
                    "请安装 Python 3.11 或 uv（https://docs.astral.sh/uv/）。",
                    file=sys.stderr,
                )
                return 1
            subprocess.run([*py_cmd, "-m", "venv", str(venv_dir)], env=env, check=True)

        ver, _ = _probe_python_version([str(py_bin)])
        if not ver or not ((3, 10) <= ver < (3, 12)):
            print(f"[FAIL] 新建虚拟环境 Python 版本 {ver} 不在 [3.10, 3.12) 范围内。", file=sys.stderr)
            return 1

    if uv:
        subprocess.run([uv, "pip", "install", "--python", str(py_bin), *studio_pkgs], env=env, check=True)
        subprocess.run(
            [uv, "pip", "install", "--python", str(py_bin), "--no-deps", "-e", "sysdoctor", "-e", "hive"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
        )
    else:
        _ensure_pip_in_venv(py_bin, None, env)
        subprocess.run([str(py_bin), "-m", "pip", "install", *studio_pkgs], env=env, check=True)
        subprocess.run(
            [str(py_bin), "-m", "pip", "install", "--no-deps", "-e", "sysdoctor", "-e", "hive"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
        )

    _ensure_pip_in_venv(py_bin, uv, env)
    if os.name == "nt":
        _write_windows_ascii_pth(venv_dir)
    print(f"[OK] Studio 隔离环境已就绪: {py_bin}")
    return 0


def install_full(env: dict[str, str]) -> int:
    """Install full AIOS workspace via `uv sync` and build `sysprobe-rs` when Cargo is present."""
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
