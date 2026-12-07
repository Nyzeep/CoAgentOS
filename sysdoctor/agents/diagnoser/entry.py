"""Diagnoser —— 把多个 Analyst 的发现综合成根因和建议。"""

import json

from sysdoctor_core import prompts
from sysdoctor_core.base import AnalystAgent, BaseAgent
from sysdoctor_core.bus import Msg
from sysdoctor_core.llm import chat_json
from sysdoctor_core.schemas import Diagnosis

ANALYSIS_TASKS = ("t_resource", "t_disk", "t_network", "t_log")
FALLBACK_AGENTS = {
    "cpu_mem": "resource_analyst",
    "disk": "storage_analyst",
    "network": "network_analyst",
    "log": "log_analyst",
}


class DiagnoserAgent(BaseAgent):
    """诊断者：只根据上游 findings 推理；证据不足时向子 Analyst 追问。"""

    SYSTEM = prompts.load("diagnoser")

    def __init__(self, name: str, bus=None, **kwargs) -> None:
        super().__init__(name, bus, **kwargs)
        self.registry: dict[str, list[str]] = {}

    def handle(self, msg: Msg) -> dict:
        if msg.kind == "task":
            return self.diagnose(msg.body.get("upstream") or {})
        if msg.kind == "revise":
            upstream = {tid: self.bus.get_result(tid) for tid in ANALYSIS_TASKS}
            return self.diagnose(upstream, issues=msg.body.get("issues") or [])
        return {"status": "failed", "need": f"Diagnoser 只处理 task/revise，收到 {msg.kind}"}

    def diagnose(self, upstream: dict, issues: list | None = None) -> dict:
        """执行一次综合诊断，最多追问 2 次。"""
        usable = {
            tid: result
            for tid, result in upstream.items()
            if result and result.get("status") == "ok"
        }
        if len(usable) < 2:
            return {"status": "failed", "need": "成功的领域分析不足 2 项，不能可靠诊断"}

        valid_refs = self._valid_refs(usable)
        evidence_ids = set().union(
            *(AnalystAgent._collect_ids(result) for result in usable.values())
        )
        context = json.dumps({"发现": usable, "合法引用": sorted(valid_refs)}, ensure_ascii=False)
        if issues:
            context += "\n【审查意见】" + json.dumps(issues, ensure_ascii=False)

        diagnosis = None
        for _ in range(3):
            diagnosis = chat_json(
                self.name,
                self.SYSTEM,
                context,
                Diagnosis,
                temperature=0.2,
                max_tokens=900,
                retries=1,
            )
            clean = self.validate(diagnosis, valid_refs)
            if not clean.ask:
                break
            answer = self.follow_up(clean.ask, evidence_ids)
            context += (
                "\n【追问】" + json.dumps(clean.ask.model_dump(), ensure_ascii=False)
                + "\n【回答】" + json.dumps(answer, ensure_ascii=False)
            )
            clean.ask = None

        if diagnosis is None:
            return {"status": "failed", "need": "模型没有产出诊断"}

        clean = self.validate(diagnosis, valid_refs)
        clean.ask = None
        if not clean.root_causes:
            return {"status": "failed", "need": "模型没有给出能被上游证据支持的根因"}

        out = clean.model_dump(by_alias=True)
        out["status"] = "ok"
        return out

    @staticmethod
    def _valid_refs(upstream: dict) -> set[str]:
        """生成所有合法的“任务id#序号”引用。"""
        return {
            f"{tid}#{index}"
            for tid, result in upstream.items()
            for index, _ in enumerate(result.get("findings") or [])
        }

    def validate(self, diagnosis: Diagnosis, valid_refs: set[str]) -> Diagnosis:
        """删除无证据根因和悬空 action。

        这里宁可少报，也不能让“看起来完整但引用伪造”的诊断进入报告。
        """
        causes = []
        for cause in diagnosis.root_causes:
            refs = [ref for ref in cause.findings if ref in valid_refs]
            if refs:
                causes.append(cause.model_copy(update={"findings": refs}))

        cause_ids = {cause.id for cause in causes}
        actions = [action for action in diagnosis.actions if action.for_ in cause_ids]

        ask = diagnosis.ask
        if causes and ask:
            # schema 不允许条件约束“有根因时 ask 必须 null”，所以在这里硬编码。
            # 小模型常一边给出完整根因、一边礼貌性追问；这种追问只会增加串行尾部。
            ask = None
        elif ask and ask.capability is None:
            # 8B 模型常漏 capability，但会把 target 写成 t_log#0/t_disk#0。
            # 任务前缀和能力的映射是系统内部确定事实，可以安全推断；推断不出就丢弃。
            inferred = next(
                (cap for prefix, cap in (
                    ("t_resource", "cpu_mem"), ("t_disk", "disk"),
                    ("t_network", "network"), ("t_log", "log"),
                ) if ask.target.startswith(prefix)),
                None,
            )
            ask = ask.model_copy(update={"capability": inferred}) if inferred else None

        dropped = len(diagnosis.root_causes) - len(causes)
        if dropped:
            self.bus.log("diagnosis_dropped", name=self.name, root_causes_dropped=dropped)
        return diagnosis.model_copy(update={"root_causes": causes, "actions": actions, "ask": ask})

    def follow_up(self, ask, evidence_ids: set[str]) -> dict:
        """把一次追问发给对应 Analyst；非法 target 先清空。"""
        target = ask.target if ask.target in evidence_ids else ""
        agent = next(
            (name for name, caps in self.registry.items() if ask.capability in caps),
            FALLBACK_AGENTS[ask.capability],
        )
        body = {"question": ask.question, "target": target}
        if ask.capability == "log":
            body["since"] = "2h"
        self.bus.log("ask_dispatch", capability=ask.capability, agent=agent, target=target)
        reply = self.bus.ask(self.name, agent, "ask", body, timeout=self.timeout)
        return reply.body
