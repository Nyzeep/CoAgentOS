"""
base.py 的离线自检。
特点：**不依赖 AIOS 内核、不依赖 Rust 二进制、不依赖故障机器**。

    uv run python -m pytest sysdoctor/tests -q

四条用例对应基类的四个"顺序正确性"承诺：
    1. 黑板先于回信；
    2. handle 抛异常不杀线程；
    3. 伪造的证据 id 被剔除；
    4. 全部伪造时降级为 ok + 零发现（而不是 failed）。
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core.base import AnalystAgent, BaseAgent       # noqa: E402
from sysdoctor_core.bus import Bus, Msg                      # noqa: E402
from sysdoctor_core.schemas import Finding, Findings         # noqa: E402


# ══════════════════════════════════════════════════════════════════
# 测试替身：只替换"干活"这一步，总线、线程、黑板全部用真的
# ══════════════════════════════════════════════════════════════════


class _EchoAgent(BaseAgent):
    """把 handle 的行为委托给外部函数，方便每个用例注入不同逻辑。

    为什么不 mock BaseAgent：这里要验的正是基类自己的顺序，
    把基类 mock 掉就等于什么都没测。
    """

    def __init__(self, bus: Bus, name: str, fn) -> None:
        # 基类的参数顺序是 (name, bus)，因为 AIOS 的 run-agent 只会传 name。
        # 这个测试替身反过来收参数，只是为了让用例读起来像"给谁、用什么行为"。
        super().__init__(name, bus)
        self.fn = fn

    def handle(self, msg: Msg) -> dict:
        return self.fn(msg)


class _FakeAnalyst(AnalystAgent):
    """跳过探针和模型，直接给数据，专门用来验证据校验。

    覆盖 collect / analyze 而不是 mock client 和 chat_json：
    这样不依赖回放 fixture，也不需要网络，任何机器上都能跑。
    """

    SUB = "disk"
    CAP = "disk"
    SYSTEM = "测试用提示词"

    def __init__(self, bus: Bus, findings: Findings) -> None:
        super().__init__("storage_analyst", bus)
        self._findings = findings

    def collect(self, msg: Msg) -> dict:
        # 只给一条真实证据，模型要是引用别的就是编造。
        return {"items": [{"id": "disk:/", "mount": "/", "use_pct": 3.1}], "anomalies": ["disk:/"]}

    def analyze(self, task: dict, data: dict) -> Findings:
        return self._findings


def _read_trace(path: str) -> list[dict]:
    """把 trace.jsonl 读成字典列表，用来断言事件顺序。"""
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


# ══════════════════════════════════════════════════════════════════
# 1. 黑板先于回信
# ══════════════════════════════════════════════════════════════════


def test_board_is_written_before_reply(tmp_path):
    """对方收到回信的那一刻，黑板里必须已经有结果。

    只断言"回信之后能查到"是不够的——那样把 put_result 挪到 reply 后面
    也照样能过。所以这里查 trace 的事件顺序。

    tmp_path 是 pytest 的临时目录夹具（首次讲解见 test_core.py 的同名参数）：
    参数写上它，pytest 就自动建一个临时目录传进来，用完自动删。
    """
    trace = str(tmp_path / "trace.jsonl")
    bus = Bus(trace)
    agent = _EchoAgent(bus, "echo", lambda m: {"status": "ok", "value": 1})

    agent.start()
    try:
        reply = bus.ask("tester", "echo", "task", {"task_id": "t1"}, timeout=5)
    finally:
        agent.stop()
        bus.close()

    # 有 task_id 时回信只带状态，正文留在黑板上。
    assert reply.kind == "task_reply"
    assert reply.body == {"task_id": "t1", "status": "ok"}
    assert bus.get_result("t1") == {"status": "ok", "value": 1}

    events = _read_trace(trace)
    board_at = next(i for i, e in enumerate(events) if e["ev"] == "board_put")
    reply_at = next(
        i for i, e in enumerate(events) if e["ev"] == "msg" and e["kind"] == "task_reply"
    )
    assert board_at < reply_at


# ══════════════════════════════════════════════════════════════════
# 2. handle 抛异常不杀线程
# ══════════════════════════════════════════════════════════════════


def test_exception_becomes_failed_and_agent_survives(tmp_path):
    """第一条消息让 handle 抛异常，agent 必须活下来并继续处理第二条。"""
    bus = Bus(str(tmp_path / "trace.jsonl"))
    calls = {"n": 0}

    def flaky(msg: Msg) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("故意失败")
        return {"status": "ok"}

    agent = _EchoAgent(bus, "flaky", flaky)
    agent.start()
    try:
        first = bus.ask("tester", "flaky", "task", {"task_id": "t1"}, timeout=5)
        second = bus.ask("tester", "flaky", "task", {"task_id": "t2"}, timeout=5)
    finally:
        agent.stop()
        bus.close()

    # 回信被压缩成状态，具体错误原因要去黑板上看。
    assert first.body["status"] == "failed"
    assert "故意失败" in bus.get_result("t1")["need"]

    # 关键：线程没死，第二条照常处理。
    assert second.body["status"] == "ok"
    assert bus.get_result("t2") == {"status": "ok"}


# ══════════════════════════════════════════════════════════════════
# 3 / 4. 证据护栏
# ══════════════════════════════════════════════════════════════════


def test_fabricated_evidence_is_removed(tmp_path):
    """模型同时引用了真证据和假证据：假的被剔掉，真结论保留。"""
    findings = Findings(
        status="ok",
        findings=[
            Finding(title="根分区快满", severity="high", evidence=["disk:/", "disk:/data"]),
        ],
    )
    agent = _FakeAnalyst(Bus(str(tmp_path / "trace.jsonl")), findings)

    out = agent.handle(Msg("planner", "storage_analyst", "task", {"task_id": "t1"}))

    assert out["status"] == "ok"
    assert out["findings"][0]["evidence"] == ["disk:/"]


def test_all_evidence_fabricated_yields_ok_and_empty(tmp_path):
    """证据全是编的：结论整条丢弃，但 status 保持 ok。

    为什么不改成 failed：健康主机本来就该返回"零发现"，
    把"模型编造"和"链路故障"混成同一个状态，DAG 会把正常巡检标红。
    """
    findings = Findings(
        status="ok",
        findings=[
            Finding(title="不存在的问题", severity="high", evidence=["disk:/data"]),
        ],
    )
    agent = _FakeAnalyst(Bus(str(tmp_path / "trace.jsonl")), findings)

    out = agent.handle(Msg("planner", "storage_analyst", "task", {"task_id": "t1"}))

    assert out["status"] == "ok"
    assert out["findings"] == []


# ══════════════════════════════════════════════════════════════════
# 5. 非法消息类型不应静默通过
# ══════════════════════════════════════════════════════════════════


def test_analyst_rejects_unknown_kind(tmp_path):
    """未知消息类型必须明确报 failed，而不是返回半个结果。"""
    agent = _FakeAnalyst(Bus(str(tmp_path / "trace.jsonl")), Findings(status="ok"))

    out = agent.handle(Msg("diagnoser", "storage_analyst", "supplement", {"question": "还有吗"}))

    assert out["status"] == "failed"
    assert "不支持的消息类型" in out["need"]


def test_empty_probe_arguments_are_not_forwarded(monkeypatch):
    """target="" 语义上等于未填写，不能触发 client 的参数长度校验。"""
    from tools.sysprobe import client

    seen = {}

    def fake_probe(sub, /, **kwargs):
        seen["sub"] = sub
        seen["kwargs"] = kwargs
        return {"items": [], "anomalies": []}

    monkeypatch.setattr(client, "probe", fake_probe)
    agent = _FakeAnalyst(Bus(os.devnull), Findings(status="ok"))

    out = AnalystAgent.collect(agent, Msg("diagnoser", "storage_analyst", "ask", {"target": "", "since": ""}))

    assert out == {"items": [], "anomalies": []}
    assert seen == {"sub": "disk", "kwargs": {}}

def test_duplicate_evidence_findings_are_deduplicated(tmp_path):
    """同一证据被模型反复复述时，只保留第一条，避免放大下游上下文。"""
    findings = Findings(
        status="ok",
        findings=[
            Finding(title="第一次", severity="high", evidence=["disk:/"]),
            Finding(title="重复", severity="high", evidence=["disk:/"]),
        ],
    )
    agent = _FakeAnalyst(Bus(str(tmp_path / "trace.jsonl")), findings)

    out = agent.handle(Msg("planner", "storage_analyst", "task", {"task_id": "t1"}))

    assert len(out["findings"]) == 1
    assert out["findings"][0]["evidence"] == ["disk:/"]
