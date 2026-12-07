"""
4 个领域 Analyst 的一致性离线自检。

为什么单独有这个文件：
    StorageAnalyst 已经有自己的细粒度测试；这个文件不再重复测"黑板顺序"之类的基线行为，
    而是把 4 个 Analyst 当成同一组插件检查：
        包格式一致 → 能力标签一致 → 回放数据可读 → 证据护栏生效。

这样做的好处是加第 5 个 Analyst 时只改 CASES 一行，
不需要复制一整份测试——pytest 的参数化会替我们展开成 4 组用例。

运行：
    uv run python -m pytest sysdoctor/tests/test_domain_analysts.py -q
"""

import json
import os
import sys

import pytest

# pytest：测试框架。这里用到它最有用的两个语法糖：
#   @pytest.mark.parametrize  —— 一份测试逻辑按多组输入自动展开；
#   monkeypatch               —— 测试期间临时替换对象，结束后自动还原。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.log_analyst.entry import LogAnalyst              # noqa: E402
from agents.network_analyst.entry import NetworkAnalyst      # noqa: E402
from agents.resource_analyst.entry import ResourceAnalyst    # noqa: E402
from agents.storage_analyst.entry import StorageAnalyst      # noqa: E402
from sysdoctor_core import base, prompts                     # noqa: E402
from sysdoctor_core.bus import Msg                           # noqa: E402
from sysdoctor_core.schemas import Answer, Finding, Findings  # noqa: E402
from tools.sysprobe import client                            # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(_HERE, "fixtures", "sysprobe")
AGENTS_ROOT = os.path.join(os.path.dirname(_HERE), "agents")

# (agent 包名, 类, 子命令, 能力标签, 提示词名, fixture 里真实存在的证据 id)
# 这份表是参数化的唯一事实来源：测试逻辑读它，后面新增 Analyst 时也先改它。
# 提示词名单独列出，是因为 capability 和文件名本来就不是同一个概念：
# "cpu_mem" 对应 resource.txt，"disk" 对应 storage.txt。
CASES = [
    ("storage_analyst", StorageAnalyst, "disk", "disk", "storage", "disk:/var"),
    ("resource_analyst", ResourceAnalyst, "resource", "cpu_mem", "resource", "proc:4242"),
    ("network_analyst", NetworkAnalyst, "net", "network", "network", "tcp:states"),
    ("log_analyst", LogAnalyst, "log", "log", "log", "log:t1"),
]


def _task(agent_name: str, cap: str) -> Msg:
    """造一条 Planner 派活消息。

    agent_name : 收件人；这里只影响 trace，不影响业务逻辑
    cap        : 能力标签，用来生成任务 id，方便失败时定位是哪一路
    """
    return Msg(
        "planner",
        agent_name,
        "task",
        {"task_id": f"t_{cap}", "focus": "一致性测试"},
    )


@pytest.mark.parametrize("agent_name,cls,sub,cap,prompt_name,valid_id", CASES, ids=[c[0] for c in CASES])
def test_agent_package_matches_class(agent_name, cls, sub, cap, prompt_name, valid_id):
    """config.json、类属性、提示词三者必须互相咬合。

    valid_id 在这个用例里没用到；参数化要求每组字段数一致，所以故意用 _ 取出来。
    下划线开头是 Python 约定："这个值按结构必须存在，但我不用"。
    """
    _ = valid_id
    package_dir = os.path.join(AGENTS_ROOT, agent_name)

    with open(os.path.join(package_dir, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)

    assert cfg["name"] == agent_name
    assert cfg["build"] == {"entry": "entry.py", "module": cls.__name__, "class": cls.__name__}
    assert cfg["capabilities"] == [cap]

    agent = cls(agent_name)
    assert agent.SUB == sub
    assert agent.CAP == cap
    assert agent.SYSTEM
    assert prompt_name in prompts.names()


@pytest.mark.parametrize("agent_name,cls,sub,cap,prompt_name,valid_id", CASES, ids=[c[0] for c in CASES])
def test_analyst_pipeline_reuses_base_and_filters_evidence(agent_name, cls, sub, cap, prompt_name, valid_id, monkeypatch):
    """回放数据 + 假模型走一遍主流程，确保证据护栏对所有 Analyst 一致生效。

    monkeypatch 是 pytest 的"临时改装"工具：
        测试里替换 client.REPLAY 和 base.chat_json；测试结束后自动恢复原值。
        比手工写 try/finally 更短，也更不容易漏还原。
    """
    _ = sub, prompt_name  # 这两个值已在包格式用例锁定，这里不需要再断言。

    monkeypatch.setattr(client, "REPLAY", FIXTURES)

    canned = Findings(
        status="ok",
        findings=[
            Finding(title="真实证据支持的发现", severity="high", evidence=[valid_id]),
            Finding(title="模型编造证据的发现", severity="high", evidence=[f"bogus:{cap}"]),
        ],
    )
    monkeypatch.setattr(base, "chat_json", lambda *args, **kwargs: canned)

    out = cls(agent_name).handle(_task(agent_name, cap))

    assert out["status"] == "ok"
    assert len(out["findings"]) == 1
    assert out["findings"][0]["evidence"] == [valid_id]
    assert out["findings"][0]["title"] != "模型编造证据的发现"


def test_log_analyst_answer_filters_invented_evidence(monkeypatch):
    """追问回答同样不能引用编造证据。"""
    monkeypatch.setattr(client, "REPLAY", FIXTURES)

    def fake_chat_json(*args, **kwargs):
        return Answer(answer="错误主要来自 demo-svc 写文件失败。", evidence=["log:t1", "log:t999"])

    monkeypatch.setattr(base, "chat_json", fake_chat_json)
    msg = Msg("diagnoser", "log_analyst", "ask", {"question": "错误主要来自哪里？", "since": "2h"})
    out = LogAnalyst("log_analyst").handle(msg)

    assert out["answer"] == "错误主要来自 demo-svc 写文件失败。"
    assert out["evidence"] == ["log:t1"]
