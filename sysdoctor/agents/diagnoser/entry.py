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
            return self.diagnose(msg.body.get("upstream") or {}, question=msg.body.get("question", ""))
        if msg.kind == "revise":
            upstream = {tid: self.bus.get_result(tid) for tid in ANALYSIS_TASKS}
            question = (self.bus.board.get("job") or {}).get("question", "")
            return self.diagnose(upstream, issues=msg.body.get("issues") or [], question=question)
        return {"status": "failed", "need": f"Diagnoser 只处理 task/revise，收到 {msg.kind}"}

    def diagnose(self, upstream: dict, issues: list | None = None, question: str = "") -> dict:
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
            *(set((result.get("evidence_map") or {}).keys()) for result in usable.values())
        )
        context = json.dumps(
            {"用户问题": question, "发现": usable, "合法引用": sorted(valid_refs), "跨域实体关联": self._entity_links(usable)},
            ensure_ascii=False,
        )
        if issues:
            context += "\n【审查意见】" + json.dumps(issues, ensure_ascii=False)

        diagnosis = None
        missing_correlated: set[str] = set()
        for attempt in range(3):
            diagnosis = chat_json(
                self.name,
                self.SYSTEM,
                context,
                Diagnosis,
                temperature=0.0,
                max_tokens=900,
                retries=1,
            )
            clean = self.validate(diagnosis, valid_refs)
            missing_correlated = self._missing_correlated(usable, clean)
            if missing_correlated and attempt < 2:
                # 跨域共享实体是任务“必须多智能体协作”的核心证据。漏掉它们不是风格问题，
                # 而是把组合故障拆碎；把缺失引用反馈给模型重分组，而不是由代码编造因果。
                context += "\n【结构校验错误】以下跨域关联 findings 没有被任何根因引用，必须合并进已有根因或单独成因：" + json.dumps(sorted(missing_correlated), ensure_ascii=False)
                continue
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
        missing_correlated = self._missing_correlated(usable, clean)
        if missing_correlated:
            return {"status": "failed", "need": f"跨域关联证据未被根因覆盖：{sorted(missing_correlated)}"}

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

    @staticmethod
    def _entity_links(upstream: dict) -> dict[str, list[str]]:
        """计算 entity -> 跨领域 finding 引用，直接告诉小模型“哪些事实该合并”。"""
        entity_refs: dict[str, dict[str, str]] = {}
        for tid, result in upstream.items():
            evidence_map = result.get("evidence_map") or {}
            for index, item in enumerate(result.get("findings") or []):
                # low 是线索不是必须解释的事故事实；强制覆盖会让 Diagnoser 为噪音反复重试，
                # 反而把串行尾部拉大。high/medium 才参与跨域覆盖约束。
                if item.get("severity") == "low":
                    continue
                ref = f"{tid}#{index}"
                for eid in item.get("evidence") or []:
                    for entity in evidence_map.get(eid) or []:
                        entity_refs.setdefault(entity, {})[tid] = ref
        return {
            entity: sorted(refs.values())
            for entity, refs in sorted(entity_refs.items())
            if len(refs) >= 2
        }

    @classmethod
    def _missing_correlated(cls, upstream: dict, diagnosis: Diagnosis) -> set[str]:
        """找出没有被根因覆盖、且实体跨领域重复出现的 findings。"""
        required = {ref for refs in cls._entity_links(upstream).values() for ref in refs}
        covered = {ref for cause in diagnosis.root_causes for ref in cause.findings}
        return required - covered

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
