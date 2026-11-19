"""
sysdoctor_core 与 sysprobe 封装的离线自检。

特点：**不依赖 AIOS 内核、不依赖 Rust 二进制、不依赖故障机器**。
所以任何机器上 clone 下来就能跑：

    uv run python -m pytest sysdoctor/tests -q

pytest 的约定：文件名 test_*.py、函数名 test_*，函数里的 assert 失败即用例失败。
不需要写 main，也不需要自己收集用例。
"""

import json
import os
import sys
import threading
import time

import pytest

# 把 sysdoctor/ 加进搜索路径。测试文件在 sysdoctor/tests/ 下，
# 所以要往上退一层才能 import 到 sysdoctor_core 和 tools。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core.bus import Bus, Msg                       # noqa: E402
from sysdoctor_core.dag import run_dag, validate             # noqa: E402
from sysdoctor_core.llm import _extract_json                 # noqa: E402
from sysdoctor_core.schemas import Diagnosis, Finding, Plan  # noqa: E402
from tools.sysprobe import client                            # noqa: E402


# ══════════════════════════════════════════════════════════════════
# schemas：好数据能进，坏数据必须被拦住
# ══════════════════════════════════════════════════════════════════


def test_plan_accepts_valid_input():
    """合法的计划应该能正常解析。"""
    plan = Plan.model_validate(
        {"subtasks": [{"id": "t_disk", "capability": "disk", "depends_on": []}]}
    )
    assert plan.subtasks[0].id == "t_disk"


@pytest.mark.parametrize(
    "payload",
    [
        {"subtasks": [{"id": "t", "capability": "kernel"}]},          # 能力不在 4 种之内
        {"subtasks": []},                                              # 一个任务都没有
        {"subtasks": [{"id": "t", "capability": "disk"}] * 7},          # 超过 6 个
    ],
)
def test_plan_rejects_invalid_input(payload):
    """非法计划必须抛 ValidationError，不能悄悄放行。"""
    with pytest.raises(Exception):
        Plan.model_validate(payload)


def test_finding_requires_evidence():
    """没有证据的结论必须被拒——这是防止模型瞎编的第一道闸。"""
    with pytest.raises(Exception):
        Finding(title="磁盘满了", severity="high", evidence=[])


def test_action_alias_roundtrip():
    """Action 的 for 字段：JSON 用 for，代码用 for_，两边都要能认。"""
    diag = Diagnosis.model_validate(
        {
            "root_causes": [{"id": "rc1", "summary": "日志写满"}],
            "actions": [{"cmd": "journalctl --vacuum-size=500M", "for": "rc1"}],
        }
    )
    # 代码里读的是 for_
    assert diag.actions[0].for_ == "rc1"
    # 序列化成 JSON 时才叫 for（需要 by_alias=True）
    assert diag.model_dump(by_alias=True)["actions"][0]["for"] == "rc1"


# ══════════════════════════════════════════════════════════════════
# llm：从模型输出里抠 JSON
# ══════════════════════════════════════════════════════════════════


def test_extract_json_from_fence():
    """模型爱用 ```json 包裹，要能剥掉。"""
    text = '好的：\n```json\n{"a": 1}\n```\n希望有帮助'
    assert json.loads(_extract_json(text)) == {"a": 1}


def test_extract_json_ignores_think_block():
    """思考链里的花括号不能被误抓——顺序错了就会拿到假数据。"""
    text = '<think>我该输出 {"fake": 1}</think>{"a": 2}'
    assert json.loads(_extract_json(text)) == {"a": 2}


# ══════════════════════════════════════════════════════════════════
# bus：发消息、等回复、超时、黑板
# ══════════════════════════════════════════════════════════════════


def test_bus_ask_and_reply(tmp_path):
    """ask 应该阻塞到对方 reply 为止，并且能把结果写进黑板。"""
    bus = Bus(str(tmp_path / "trace.jsonl"))
    bus.register("planner")
    bus.register("analyst")

    def worker():
        """模拟另一个智能体：收到请求 → 写黑板 → 回复。"""
        req = bus.recv("analyst", timeout=3)
        bus.put_result("t_disk", {"ok": True})
        bus.reply(req, {"task_id": "t_disk"})

    threading.Thread(target=worker, daemon=True).start()

    reply = bus.ask("planner", "analyst", "task", {"task_id": "t_disk"}, timeout=3)
    assert reply.kind == "task_reply"
    assert bus.get_result("t_disk") == {"ok": True}

    bus.close()
    # trace 至少要记录两条（发出 + 回复）
    lines = (tmp_path / "trace.jsonl").read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) >= 2


def test_bus_ask_timeout(tmp_path):
    """没人回复时必须抛 TimeoutError，不能永远挂着。"""
    bus = Bus(str(tmp_path / "trace.jsonl"))
    bus.register("planner")
    bus.register("analyst")
    with pytest.raises(TimeoutError):
        bus.ask("planner", "analyst", "task", {}, timeout=0.2)
    # 超时后等待槽必须被清掉，否则会内存泄漏
    assert bus.stats()["waiting"] == 0
    bus.close()


# ══════════════════════════════════════════════════════════════════
# dag：计划校验与并行调度
# ══════════════════════════════════════════════════════════════════

CAPS = frozenset({"cpu_mem", "disk", "network", "log"})


def test_validate_detects_cycle():
    """成环的计划必须被拦下，否则运行时会互相等死。"""
    tasks = {
        "a": {"capability": "disk", "depends_on": ["b"]},
        "b": {"capability": "log", "depends_on": ["a"]},
    }
    assert validate(tasks, CAPS) != []


def test_validate_detects_unknown_capability_and_missing_dep():
    assert validate({"a": {"capability": "kernel", "depends_on": []}}, CAPS) != []
    assert validate({"a": {"capability": "disk", "depends_on": ["zzz"]}}, CAPS) != []
    assert validate({"a": {"capability": "disk", "depends_on": []}}, CAPS) == []


def test_run_dag_parallel_is_faster_than_serial():
    """4 个无依赖任务必须真并行：耗时应接近单个任务的耗时。"""
    tasks = {
        f"t{i}": {"id": f"t{i}", "capability": cap, "depends_on": []}
        for i, cap in enumerate(["cpu_mem", "disk", "network", "log"])
    }

    def execute(task):
        time.sleep(0.2)
        return {"status": "ok"}

    started = time.time()
    state = run_dag(tasks, execute, max_parallel=4, known_caps=CAPS)
    elapsed = time.time() - started

    assert all(v == "done" for v in state.values())
    assert elapsed < 0.6, f"没有并行，耗时 {elapsed:.2f}s"


def test_run_dag_hard_dependency_skips_downstream():
    """hard 依赖的上游失败时，下游应被跳过而不是照跑。"""
    tasks = {
        "a": {"id": "a", "capability": "disk", "depends_on": []},
        "b": {"id": "b", "capability": "log", "depends_on": ["a"], "hard": True},
    }
    state = run_dag(
        tasks,
        lambda t: {"status": "failed"} if t["id"] == "a" else {"status": "ok"},
        max_parallel=2,
        known_caps=CAPS,
    )
    assert state == {"a": "failed", "b": "skipped"}


# ══════════════════════════════════════════════════════════════════
# sysprobe 封装：回放模式（不需要 Rust 二进制）
# ══════════════════════════════════════════════════════════════════


def test_client_replay(tmp_path, monkeypatch):
    """设了 SYSPROBE_REPLAY 就只读文件，不执行二进制。"""
    (tmp_path / "disk.json").write_text(
        '{"items": [{"id": "disk:/var"}], "anomalies": ["disk:/var"]}', encoding="utf-8"
    )
    monkeypatch.setattr(client, "REPLAY", str(tmp_path))
    result = client.disk()
    assert result["anomalies"] == ["disk:/var"]


def test_client_rejects_bad_input():
    """白名单校验：未知子命令和脏参数都要在本地拦掉，不能交给二进制。"""
    assert "error" in client.probe("nope")
    assert "error" in client.probe("disk", target="a b; rm -rf /")
    assert "error" in client.probe("disk", foo="1")


def test_client_missing_binary(monkeypatch):
    """二进制不存在时返回错误字典，不能抛异常（会永久禁用该工具）。"""
    monkeypatch.setattr(client, "BIN", "/nonexistent/sysprobe")
    monkeypatch.setattr(client, "REPLAY", None)
    result = client.disk()
    assert "error" in result
