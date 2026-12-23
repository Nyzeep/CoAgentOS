#!/usr/bin/env python3
"""One-click resumable model downloader supporting ModelScope and Hugging Face.

All caches and downloads stay inside the repository's `.coagent/` directory
(never polluting C: on Windows or home directory on shared cloud servers).
Works out-of-the-box with just `requests`, and uses `huggingface_hub` /
`modelscope` automatically when available.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
COAGENT_DIR = REPO_ROOT / ".coagent"
DEFAULT_MODELS_DIR = COAGENT_DIR / "models"
DEFAULT_CACHE_DIR = COAGENT_DIR / "cache"
CATALOG_PATH = Path(__file__).resolve().parent / "model_catalog.json"

SKIP_SUFFIXES = (".md", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf")
SKIP_NAMES = {".gitattributes", ".gitignore", "README.md", "LICENSE.txt"}


def configure_local_caches(cache_root: Path = DEFAULT_CACHE_DIR) -> dict[str, str]:
    """Redirect HF / ModelScope / pip / temp caches into the workspace."""
    mapping = {
        "HF_HOME": cache_root / "huggingface",
        "HUGGINGFACE_HUB_CACHE": cache_root / "huggingface" / "hub",
        "MODELSCOPE_CACHE": cache_root / "modelscope",
        "TORCH_HOME": cache_root / "torch",
        "PIP_CACHE_DIR": cache_root / "pip",
        "UV_CACHE_DIR": cache_root / "uv",
    }
    out = {}
    for key, path in mapping.items():
        path.mkdir(parents=True, exist_ok=True)
        os.environ[key] = str(path)
        out[key] = str(path)
    return out


def load_catalog() -> dict[str, Any]:
    if not CATALOG_PATH.exists():
        return {"default_model_id": "", "models": []}
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def slugify_repo(repo_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "--", repo_id.strip("/"))


def resolve_repo(model_or_repo: str, source: str) -> tuple[str, dict[str, Any] | None]:
    catalog = load_catalog()
    for item in catalog.get("models") or []:
        if model_or_repo == item["id"] or model_or_repo == item.get("served_name"):
            if source == "modelscope":
                return item.get("ms_repo") or item["hf_repo"], item
            return item["hf_repo"], item
    return model_or_repo.strip(), None


def _emit_fn(jsonl: bool, callback: Callable[[dict[str, Any]], None] | None):
    def emit(event: dict[str, Any]) -> None:
        event.setdefault("ts", time.time())
        if callback is not None:
            callback(event)
        if jsonl:
            print(json.dumps(event, ensure_ascii=False), flush=True)
        else:
            kind = event.get("ev")
            if kind == "progress":
                pct = event.get("pct", 0.0)
                cur = event.get("file", "")
                spd = event.get("speed_mb_s", 0.0)
                done_mb = event.get("downloaded_mb", 0.0)
                total_mb = event.get("total_mb", 0.0)
                print(
                    f"\r[{pct:5.1f}%] {done_mb:.1f}/{total_mb:.1f} MB ({spd:.1f} MB/s) · {cur[:40]:<40}",
                    end="",
                    flush=True,
                )
            elif kind in ("start", "info", "file_done", "done", "error"):
                print(f"\n[{kind.upper()}] {event.get('message', '')}", flush=True)

    return emit


def _should_skip(rel_path: str) -> bool:
    name = Path(rel_path).name
    if name in SKIP_NAMES:
        return True
    if any(rel_path.lower().endswith(sfx) for sfx in SKIP_SUFFIXES):
        return True
    return False


def _list_hf_files(repo_id: str, endpoint: str, token: str, timeout: float = 20.0) -> list[dict[str, Any]]:
    import requests

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    url = f"{endpoint.rstrip('/')}/api/models/{repo_id}/tree/main?recursive=true"
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    files = []
    for item in resp.json():
        if item.get("type") != "file":
            continue
        rel = item.get("path", "")
        if not rel or _should_skip(rel):
            continue
        size = int(item.get("size") or (item.get("lfs") or {}).get("size") or 0)
        dl_url = f"{endpoint.rstrip('/')}/{repo_id}/resolve/main/{quote(rel, safe='/')}"
        files.append({"path": rel, "size": size, "url": dl_url})
    return files


def _list_ms_files(repo_id: str, token: str, timeout: float = 20.0) -> list[dict[str, Any]]:
    import requests

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    url = f"https://www.modelscope.cn/api/v1/models/{repo_id}/repo/files?Recursive=True"
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    raw_files = (payload.get("Data") or {}).get("Files") or []
    files = []
    for item in raw_files:
        if item.get("Type") != "blob":
            continue
        rel = item.get("Path", "")
        if not rel or _should_skip(rel):
            continue
        size = int(item.get("Size") or 0)
        dl_url = f"https://www.modelscope.cn/api/v1/models/{repo_id}/repo?Revision=master&FilePath={quote(rel, safe='')}"
        files.append({"path": rel, "size": size, "url": dl_url})
    return files


def _download_file_resumable(
    url: str,
    dest: Path,
    expected_size: int,
    headers: dict[str, str],
    on_bytes: Callable[[int], None],
    cancel_check: Callable[[], bool] | None = None,
    timeout: float = 60.0,
) -> int:
    import requests

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and expected_size > 0 and dest.stat().st_size == expected_size:
        on_bytes(expected_size)
        return expected_size

    part = dest.with_suffix(dest.suffix + ".part")
    resume_from = part.stat().st_size if part.exists() else 0
    if expected_size > 0 and resume_from > expected_size:
        part.unlink(missing_ok=True)
        resume_from = 0

    req_headers = dict(headers)
    if resume_from > 0:
        req_headers["Range"] = f"bytes={resume_from}-"

    downloaded = resume_from
    if resume_from > 0:
        on_bytes(resume_from)

    with requests.get(url, headers=req_headers, stream=True, timeout=timeout, allow_redirects=True) as resp:
        if resp.status_code == 416 and expected_size > 0 and resume_from >= expected_size:
            part.replace(dest)
            return resume_from
        resp.raise_for_status()
        if resp.status_code == 200 and resume_from > 0:
            resume_from = 0
            downloaded = 0
        mode = "ab" if resume_from > 0 and resp.status_code == 206 else "wb"
        with open(part, mode) as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if cancel_check and cancel_check():
                    raise InterruptedError("下载已取消")
                if not chunk:
                    continue
                fh.write(chunk)
                downloaded += len(chunk)
                on_bytes(len(chunk))

    part.replace(dest)
    return downloaded


def download_model(
    model_or_repo: str,
    *,
    source: str = "modelscope",
    target_dir: str | Path | None = None,
    token: str = "",
    dry_run: bool = False,
    jsonl: bool = False,
    callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Download a model repository using resumable streaming HTTP into `.coagent/models/`."""
    configure_local_caches()
    emit = _emit_fn(jsonl, callback)
    repo_id, meta = resolve_repo(model_or_repo, source)
    out_dir = Path(target_dir) if target_dir else (DEFAULT_MODELS_DIR / slugify_repo(repo_id))
    out_dir.mkdir(parents=True, exist_ok=True)

    endpoint = {
        "huggingface": "https://huggingface.co",
        "hf-mirror": "https://hf-mirror.com",
        "modelscope": "https://www.modelscope.cn",
    }.get(source, "https://www.modelscope.cn")

    emit({"ev": "start", "repo": repo_id, "source": source, "target": str(out_dir), "message": f"解析 {source}: {repo_id}"})

    try:
        if source == "modelscope":
            files = _list_ms_files(repo_id, token)
        else:
            files = _list_hf_files(repo_id, endpoint, token)
    except Exception as exc:
        if source == "modelscope" and meta and meta.get("ms_fallback_repo") and repo_id != meta["ms_fallback_repo"]:
            repo_id = meta["ms_fallback_repo"]
            emit({"ev": "info", "message": f"魔搭量化仓不可达，尝试备选仓 {repo_id}"})
            files = _list_ms_files(repo_id, token)
        else:
            msg = f"获取文件列表失败 ({source}/{repo_id}): {exc}"
            emit({"ev": "error", "message": msg})
            return {"status": "error", "error": msg, "repo": repo_id, "source": source}

    if not files:
        msg = f"仓库 {repo_id} 未找到可下载的模型文件"
        emit({"ev": "error", "message": msg})
        return {"status": "error", "error": msg, "repo": repo_id, "source": source}

    total_bytes = sum(f["size"] for f in files)
    free_bytes = shutil.disk_usage(out_dir).free
    if total_bytes > 0 and free_bytes < total_bytes + 512 * 1024 * 1024:
        msg = f"磁盘空间不足：需要约 {total_bytes / 1024**3:.1f} GB，当前可用 {free_bytes / 1024**3:.1f} GB"
        emit({"ev": "error", "message": msg})
        return {"status": "error", "error": msg, "repo": repo_id, "source": source}

    if dry_run:
        summary = {
            "status": "dry_run",
            "repo": repo_id,
            "source": source,
            "target": str(out_dir),
            "file_count": len(files),
            "total_gb": round(total_bytes / (1024**3), 2),
            "files": [{"path": f["path"], "size_mb": round(f["size"] / 1024**2, 2)} for f in files],
        }
        emit({"ev": "done", **summary, "message": f"预检完成：{len(files)} 个文件，共 {summary['total_gb']} GB"})
        return summary

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    downloaded_total = 0
    started = time.monotonic()
    last_emit = 0.0

    def add_bytes(delta: int, current_file: str) -> None:
        nonlocal downloaded_total, last_emit
        downloaded_total += delta
        now = time.monotonic()
        if now - last_emit >= 0.25 or (total_bytes > 0 and downloaded_total >= total_bytes):
            last_emit = now
            elapsed = max(now - started, 0.05)
            speed_mb_s = (downloaded_total / (1024**2)) / elapsed
            pct = (downloaded_total / total_bytes * 100.0) if total_bytes else 0.0
            emit(
                {
                    "ev": "progress",
                    "repo": repo_id,
                    "file": current_file,
                    "downloaded_mb": round(downloaded_total / (1024**2), 2),
                    "total_mb": round(total_bytes / (1024**2), 2),
                    "pct": round(min(pct, 100.0), 1),
                    "speed_mb_s": round(speed_mb_s, 2),
                }
            )

    try:
        for item in files:
            dest = out_dir / item["path"]
            _download_file_resumable(
                item["url"],
                dest,
                item["size"],
                headers,
                lambda n, p=item["path"]: add_bytes(n, p),
                cancel_check=cancel_check,
            )
            emit({"ev": "file_done", "file": item["path"], "message": f"完成 {item['path']}"})
    except InterruptedError:
        msg = "下载已暂停/取消，再次执行将自动断点续传"
        emit({"ev": "error", "message": msg})
        return {"status": "cancelled", "error": msg, "target": str(out_dir)}
    except Exception as exc:
        msg = f"下载失败: {exc}（再次执行可断点续传）"
        emit({"ev": "error", "message": msg})
        return {"status": "error", "error": msg, "target": str(out_dir)}

    manifest = {
        "repo": repo_id,
        "source": source,
        "model_id": meta["id"] if meta else model_or_repo,
        "served_name": meta["served_name"] if meta else slugify_repo(repo_id),
        "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file_count": len(files),
        "total_bytes": total_bytes,
    }
    (out_dir / ".coagent_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    result = {"status": "done", "target": str(out_dir), **manifest}
    emit({"ev": "done", **result, "message": f"下载完成：{out_dir}"})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="CoAgentOS 一键模型下载器（ModelScope / Hugging Face / HF-Mirror）")
    parser.add_argument("model", nargs="?", default="qwen3.5-9b-w4a16", help="目录 ID 或 HF/MS 仓名（如 Qwen/Qwen3.5-9B）")
    parser.add_argument("--source", choices=["modelscope", "huggingface", "hf-mirror"], default="modelscope", help="下载源，国内默认推荐 modelscope")
    parser.add_argument("--target", default="", help="保存目录（默认 <repo>/.coagent/models/<slug>）")
    parser.add_argument("--token", default=os.environ.get("HF_TOKEN") or os.environ.get("MODELSCOPE_API_TOKEN") or "", help="可选访问令牌")
    parser.add_argument("--list", action="store_true", help="列出预置模型目录")
    parser.add_argument("--dry-run", action="store_true", help="仅检查仓库文件列表与大小，不下载权重")
    parser.add_argument("--jsonl", action="store_true", help="输出 JSONL 进度事件（供 Studio 调用）")
    args = parser.parse_args()

    if args.list:
        print(json.dumps(load_catalog(), ensure_ascii=False, indent=2))
        return 0

    res = download_model(
        args.model,
        source=args.source,
        target_dir=args.target or None,
        token=args.token,
        dry_run=args.dry_run,
        jsonl=args.jsonl,
    )
    return 0 if res.get("status") in ("done", "dry_run") else 1


if __name__ == "__main__":
    raise SystemExit(main())
