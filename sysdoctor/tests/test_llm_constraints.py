"""LLM 输出约束的离线自检。"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core import llm                          # noqa: E402
from sysdoctor_core.schemas import Finding, Findings    # noqa: E402


def test_model_schema_forbids_extra_fields():
    """模型多写契约外字段时必须失败，不能被 pydantic 静默吞掉。"""
    with pytest.raises(Exception):
        Finding.model_validate(
            {
                "title": "磁盘满",
                "severity": "high",
                "evidence": ["disk:/var"],
                "made_up_probe_result": {"use_pct": 99},
            }
        )


def test_chat_json_uses_strict_schema_by_default(monkeypatch):
    """本地 vLLM 模式下，chat_json 默认应把 strict schema 传给内核。"""
    seen = {}

    def fake_post(agent, query, timeout):
        # seen 是普通字典，但因为在闭包里最外层赋值的是 seen["x"]，
        # 不需要 nonlocal；只有重新绑定 seen 本身才需要。
        seen["response_format"] = query.response_format
        seen["temperature"] = query.temperature
        return '{"status":"ok","findings":[]}'

    monkeypatch.setattr(llm, "_post", fake_post)
    out = llm.chat_json("tester", "system", "user", Findings)

    assert out.status == "ok"
    assert seen["temperature"] == 0.2
    assert seen["response_format"]["type"] == "json_schema"
    assert seen["response_format"]["json_schema"]["strict"] is True
    assert seen["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
