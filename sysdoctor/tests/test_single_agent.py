"""single-agent 对照组的离线契约测试。"""

from eval import run_single_agent
from eval.run_single_agent import SingleCause, SingleDiagnosis, validate
from sysdoctor_core.schemas import Action


def test_single_agent_filters_fabricated_evidence():
    """真实证据保留、伪造证据和悬空 action 剔除，对齐多智能体护栏。"""
    found = SingleDiagnosis(
        root_causes=[
            SingleCause(id="rc1", summary="真实", evidence=["disk:/var", "bogus"], confidence=0.8),
            SingleCause(id="rc2", summary="伪造", evidence=["bogus"], confidence=0.8),
        ],
        actions=[Action(cmd="df -h /var", purpose="确认", for_="rc1")],
    )
    clean = validate(found, {"disk:/var"})
    assert [cause.id for cause in clean.root_causes] == ["rc1"]
    assert clean.root_causes[0].evidence == ["disk:/var"]
    assert len(clean.actions) == 1


def test_single_agent_run_once_uses_one_model_call(monkeypatch):
    """用假探针和假模型验证计时链路，不依赖 GPU。"""
    monkeypatch.setattr(
        run_single_agent,
        "PROBES",
        {
            "resource": lambda: {"items": [{"id": "proc:4242"}]},
            "disk": lambda: {"items": [{"id": "disk:/var"}]},
            "network": lambda: {"items": []},
            "log": lambda: {"items": [{"id": "log:t1"}]},
        },
    )
    calls = []

    def fake_chat(*args, **kwargs):
        calls.append(args)
        return SingleDiagnosis(
            root_causes=[SingleCause(id="rc1", summary="组合故障", evidence=["proc:4242", "disk:/var", "log:t1"], confidence=0.9)]
        )

    monkeypatch.setattr(run_single_agent, "chat_json", fake_chat)
    out = run_single_agent.run_once("为什么慢？")
    assert out["status"] == "ok"
    assert len(calls) == 1
    assert out["duration_ms"] >= 0
