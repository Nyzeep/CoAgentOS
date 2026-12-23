"""sysprobe Rust 探针的 Python 唯一入口（参数白名单、异常吞没、支持回放）。"""

import contextlib
import json
import os
import re
import subprocess
from collections.abc import Iterator

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))

BIN = os.environ.get(
    "SYSPROBE_BIN",
    os.path.join(
        _REPO_ROOT,
        "sysprobe-rs",
        "target",
        "release",
        "sysprobe.exe" if os.name == "nt" else "sysprobe",
    ),
)
REPLAY = os.environ.get("SYSPROBE_REPLAY")
TIMEOUT = float(os.environ.get("SYSPROBE_TIMEOUT", "15"))

SUBS = frozenset({"brief", "resource", "disk", "net", "log", "guard"})
KEYS = frozenset({"target", "since", "cmd"})
SAFE_ARG = re.compile(r"^[\w./:@-]{1,128}$")


@contextlib.contextmanager
def replay_context(replay_dir: str | None) -> Iterator[None]:
    """在作用域内临时切换回放目录，结束后自动恢复。"""
    global REPLAY
    prev = REPLAY
    REPLAY = replay_dir
    try:
        yield
    finally:
        REPLAY = prev


def _replay_file(sub: str, target: str | None) -> str:
    if not target:
        return os.path.join(REPLAY or "", f"{sub}.json")
    safe_name = re.sub(r"\W", "_", target)
    return os.path.join(REPLAY or "", f"{sub}@{safe_name}.json")


def probe(sub: str, /, **args) -> dict:
    """执行一次只读探针采集；任何失败统一返回 {'error': ...}，绝不抛异常。

    不抛异常的原因：AIOS 工具管理器在工具抛异常后会将其留在冲突表并永久跳过。
    """
    try:
        if sub not in SUBS:
            return {"error": f"未知子命令 {sub}"}
        unknown = set(args) - KEYS
        if unknown:
            return {"error": f"不支持的参数 {sorted(unknown)}"}

        argv = [BIN, sub]
        for key, value in args.items():
            text = str(value)
            if key != "cmd" and not SAFE_ARG.match(text):
                return {"error": f"参数 {key} 格式不合法"}
            argv.append(f"--{key}={text}")

        # guard 为纯函数，即使在回放模式下仍真实执行
        if REPLAY and sub != "guard":
            path = _replay_file(sub, args.get("target"))
            with open(path, encoding="utf-8") as f:
                return json.load(f)

        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
        )
        if proc.returncode != 0:
            return {"error": (proc.stderr or "sysprobe 执行失败").strip()[:300]}
        return json.loads(proc.stdout)

    except FileNotFoundError:
        return {"error": f"找不到 sysprobe 二进制：{BIN}（Linux 下执行 cargo build --release）"}
    except json.JSONDecodeError as exc:
        return {"error": f"sysprobe 输出不是合法 JSON：{exc}"}
    except Exception as exc:
        return {"error": str(exc)[:300]}


def brief() -> dict:
    return probe("brief")


def resource(target: str | None = None) -> dict:
    return probe("resource") if target is None else probe("resource", target=target)


def disk(target: str | None = None) -> dict:
    return probe("disk") if target is None else probe("disk", target=target)


def net(target: str | None = None) -> dict:
    return probe("net") if target is None else probe("net", target=target)


def log(since: str = "2h", target: str | None = None) -> dict:
    args: dict = {"since": since}
    if target:
        args["target"] = target
    return probe("log", **args)


def guard(cmd: str) -> dict:
    return probe("guard", cmd=cmd)


def check(result: dict) -> bool:
    return isinstance(result, dict) and "error" not in result
