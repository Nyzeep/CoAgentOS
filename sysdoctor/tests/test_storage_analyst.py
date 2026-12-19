"""
StorageAnalyst 的离线自检。

全离线：探针走 SYSPROBE_REPLAY 读 fixture，模型用假的 chat_json 顶替，
所以不需要 Rust 二进制、不需要内核、不需要网络。

    uv run python -m pytest sysdoctor/tests/test_storage_analyst.py -q
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.storage_analyst.entry import StorageAnalyst       # noqa: E402
from sysdoctor_core import base                              # noqa: E402
from sysdoctor_core.bus import Msg                           # noqa: E402
from sysdoctor_core.schemas import Findings, SeverityReport         # noqa: E402
from tools.sysprobe import client                            # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(_HERE, "fixtures", "sysprobe")
AGENT_DIR = os.path.join(os.path.dirname(_HERE), "agents", "storage_analyst")


def _task(task_id: str = "t_disk") -> Msg:
    """造一条 Planner 派活的 task 消息。"""
    return Msg("planner", "storage_analyst", "task", {"task_id": task_id, "focus": "重点看 /var"})


# ══════════════════════════════════════════════════════════════════
# 1. 包格式：AIOS 能不能正确找到这个类
# ══════════════════════════════════════════════════════════════════


def test_config_declares_entry_and_capability():
    """config.json 必须能被 AIOS 读懂：入口文件名、类名、能力标签。

    Cerebrum 的 load_agent 会读 build.entry 找文件、读 build.class 找类，
    再用 agent_class(agent_name) 构造。任一项写错，加载阶段就失败。
    """
    with open(os.path.join(AGENT_DIR, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)

    assert cfg["name"] == "storage_analyst"
    assert cfg["build"]["entry"] == "entry.py"
    assert cfg["build"]["class"] == "StorageAnalyst"
    assert cfg["capabilities"] == ["disk"]


def test_agent_can_be_built_with_name_only():
    """只传一个名字就要能构造成功——这是 AIOS runner 的调用方式。"""
    agent = StorageAnalyst("storage_analyst")

    assert agent.name == "storage_analyst"
    assert agent.SUB == "disk"
    assert agent.CAP == "disk"
    assert "/var" in agent.SYSTEM or "磁盘" in agent.SYSTEM


# ══════════════════════════════════════════════════════════════════
# 2. 主流程：回放数据 → 假模型 → 证据校验
# ══════════════════════════════════════════════════════════════════


def test_model_only_scores_severity_and_code_expands_evidence(monkeypatch):
    """新契约下模型只给 severity；evidence 由 anomalies 顺序确定性展开。"""
    monkeypatch.setattr(client, "REPLAY", FIXTURES)

    # 打桩：不真的调模型，直接返回两个定级；fixture 里正好有两个 disk anomaly。
    # 打在 base 模块上，因为 base.py 是 `from ... import chat_json`，
    # 它自己模块里存了一份引用，改 llm 模块里的名字不会生效。
    monkeypatch.setattr(base, "chat_json", lambda *args, **kwargs: SeverityReport(severities=["high", "medium"]))

    out = StorageAnalyst("storage_analyst").handle(_task())

    assert out["status"] == "ok"
    assert [item["evidence"] for item in out["findings"]] == [["disk:/var"], ["disk:/boot"]]
    assert [item["severity"] for item in out["findings"]] == ["high", "medium"]
    assert out["findings"][0]["title"] == "/var 空间使用率异常"


def test_model_input_only_contains_anomaly_items(monkeypatch):
    """模型输入只保留待定级异常，避免正常背景项放大 prefill 并分散注意力。"""
    monkeypatch.setattr(client, "REPLAY", FIXTURES)
    seen = {}

    def fake_chat_json(agent, system, user, *args, **kwargs):
        seen["user"] = user
        return SeverityReport(severities=["high", "medium"])

    monkeypatch.setattr(base, "chat_json", fake_chat_json)
    out = StorageAnalyst("storage_analyst").handle(_task())

    assert out["status"] == "ok"
    assert "disk:/var" in seen["user"]
    assert "disk:/boot" in seen["user"]
    assert 'disk:/"' not in seen["user"]
    assert "已省略 1 条非异常 items" in seen["user"]
    assert "severities 必须恰好 2 项" in seen["user"]


def test_probe_error_does_not_call_model(tmp_path, monkeypatch):
    """探针失败时不调模型，直接返回 failed。

    tmp_path 是空目录，回放时找不到 disk.json，client.probe 会返回
    {"error": ...} 而不是抛异常 —— 这正好验证"工具层不抛异常"的约定。
    """
    monkeypatch.setattr(client, "REPLAY", str(tmp_path))

    called = {"n": 0}

    def spy(*args, **kwargs):
        called["n"] += 1
        return Findings(status="ok")

    monkeypatch.setattr(base, "chat_json", spy)

    out = StorageAnalyst("storage_analyst").handle(_task())

    assert out["status"] == "failed"
    assert out["findings"] == []
    assert "error" in out["need"].lower() or "找不到" in out["need"]
    assert called["n"] == 0, "探针已经失败，不该再花一次模型调用"


# ══════════════════════════════════════════════════════════════════
# 3. run-agent 单跑入口
# ══════════════════════════════════════════════════════════════════


def test_run_wraps_task_input_as_task_message(monkeypatch):
    """run("...") 要能用，内部就是自己给自己造一条 task 消息。"""
    monkeypatch.setattr(client, "REPLAY", FIXTURES)
    monkeypatch.setattr(
        base,
        "chat_json",
        lambda *args, **kwargs: SeverityReport(severities=["medium", "high"]),
    )

    out = StorageAnalyst("storage_analyst").run("看看磁盘")

    assert out["status"] == "ok"
    assert out["findings"][0]["evidence"] == ["disk:/var"]


def test_many_anomalies_are_bounded_and_marked(monkeypatch):
    """真实机器的噪音可能超过输出上限：降级保留前 8 条，并显式记录剩余 id。"""
    ids = [f"log:t{index}" for index in range(1, 11)]
    data = {
        "anomalies": ids,
        "items": [
            {"id": eid, "count": 30, "unit": "demo-svc", "entities": []}
            for eid in ids
        ],
    }
    monkeypatch.setattr(client, "probe", lambda *args, **kwargs: data)
    seen = {}

    def fake_chat_json(agent, system, user, *args, **kwargs):
        seen["user"] = user
        return SeverityReport(severities=["medium"] * 8)

    monkeypatch.setattr(base, "chat_json", fake_chat_json)
    out = StorageAnalyst("storage_analyst").handle(_task())

    assert out["status"] == "ok"
    assert len(out["findings"]) == 8
    assert out["omitted_anomalies"] == ["log:t9", "log:t10"]
    assert "log:t8" in seen["user"]
    assert "log:t9" not in seen["user"]
    assert "另有 2 条 anomalies 未送入本次定级" in seen["user"]
