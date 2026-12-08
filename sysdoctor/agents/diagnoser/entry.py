"""Diagnoser —— 把多个 Analyst 的发现综合成根因和建议。"""

import json
import re
import shlex

from sysdoctor_core import prompts
from sysdoctor_core.base import AnalystAgent, BaseAgent
from sysdoctor_core.bus import Msg
from sysdoctor_core.llm import chat_json
from sysdoctor_core.schemas import CompactDiagnosis, Diagnosis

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
        if msg.kind == "approve":
            # P3 的后半段：Reviewer 审完把标注交回 Diagnoser，
            # 由 Diagnoser 合并进最终诊断文档（职责分离：只有它能改诊断）。
            # 这里不调模型：Reviewer 的标注已经是确定性 guard 结果，
            # 再让 8B 复述一遍只会增加延迟和新的幻觉面。
            diagnosis = self.bus.get_result("t_diag")
            if not diagnosis:
                return {"status": "failed", "need": "approve 时黑板里没有 t_diag"}
            merged = dict(diagnosis)
            merged["review_verdict"] = "approve"
            merged["review_notes"] = list(msg.body.get("notes") or [])
            self.bus.put_result("t_diag", merged)
            return {"status": "ok", "approved": True}
        return {"status": "failed", "need": f"Diagnoser 只处理 task/revise/approve，收到 {msg.kind}"}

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
        finding_lines = []
        for tid, result in usable.items():
            for index, item in enumerate(result.get("findings") or []):
                detail = item.get("detail", "")
                # deterministic detail 形如 “evidence: key=value; ...”。dense 格式单独列出 evidence，
                # 因此去掉重复前缀；partition 比 split 更安全，缺少分隔符时不会抛异常。
                _, sep, facts = detail.partition(": ")
                evidence = ",".join(item.get("evidence") or [""])
                finding_lines.append(
                    f"{tid}#{index}|{item.get('severity')}|{evidence}|{facts if sep else detail}"
                )
        # JSON 对象视图里每个 finding 都重复 ref/severity/title/detail/evidence 五组键名；
        # 对 8B 模型来说这些键名只是 prefill 成本。竖线表格把字段语义压缩到表头一次，
        # 实测 prompt token 约减半，同时保留所有事实数字。
        context = (
            f"用户问题: {question}\n"
            "发现(ref|severity|evidence|facts):\n"
            + "\n".join(finding_lines)
            + "\n跨域实体关联: "
            + json.dumps(self._entity_links(usable), ensure_ascii=False)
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
                CompactDiagnosis,
                temperature=0.0,
                max_tokens=220,
                retries=1,
            ).to_diagnosis()
            clean = self._merge_correlated(usable, self.validate(diagnosis, valid_refs))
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

        clean = self._merge_correlated(usable, self.validate(diagnosis, valid_refs))
        clean.ask = None
        if not clean.root_causes:
            return {"status": "failed", "need": "模型没有给出能被上游证据支持的根因"}
        missing_correlated = self._missing_correlated(usable, clean)
        if missing_correlated:
            return {"status": "failed", "need": f"跨域关联证据未被根因覆盖：{sorted(missing_correlated)}"}

        actions = self._suggest_actions(clean, usable)
        out = clean.model_copy(update={"actions": actions}).model_dump(by_alias=True)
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

    @classmethod
    def _merge_correlated(cls, upstream: dict, diagnosis: Diagnosis) -> Diagnosis:
        """把同一实体跨域证据确定性并到同一个根因。

        小模型即使看到了 entity 关联，也常把同一服务拆成两个“根因”。是否共享
        pid/unit 是探针给出的确定事实，不需要模型再投票；合并只移动已有引用，
        不新增任何事实，因此不会引入 hallucination。
        """
        causes = list(diagnosis.root_causes)
        changed = False
        for refs in cls._entity_links(upstream).values():
            positions = [
                index for index, cause in enumerate(causes)
                if set(refs) & set(cause.findings)
            ]
            if not positions:
                # 模型常只写触发因果链的 disk/log，完全漏掉 unit 关联。若当前只有一个根因，
                # 关联证据归属没有歧义，直接并入该根因；多个根因时才不能猜。
                if len(causes) != 1:
                    continue
                positions = [0]
            target = positions[0]
            target_refs = list(causes[target].findings)
            for position in positions[1:]:
                moving = [ref for ref in causes[position].findings if ref in refs and ref not in target_refs]
                if not moving:
                    continue
                target_refs += moving
                remaining = [ref for ref in causes[position].findings if ref not in moving]
                causes[position] = causes[position].model_copy(update={"findings": remaining})
                changed = True

            # 模型有时只写 log/disk，漏掉同一 unit 的 resource 证据。该证据不是新事实，
            # 只是 entity 关联中必然存在的另一半；直接补入可避免一次 2–4s 的结构性重试。
            present = {ref for cause in causes for ref in cause.findings}
            missing = [ref for ref in refs if ref not in present and ref not in target_refs]
            if missing:
                target_refs += missing
                changed = True
            causes[target] = causes[target].model_copy(update={"findings": target_refs})

        if not changed:
            return diagnosis
        causes = [cause for cause in causes if cause.findings]
        causes = [cause.model_copy(update={"id": f"rc{index}"}) for index, cause in enumerate(causes, 1)]
        return diagnosis.model_copy(update={"root_causes": causes})

    @staticmethod
    def _fields(detail: str) -> dict[str, str]:
        """从 deterministic detail 中提取 key=value；只用于命令模板，不反向改写事实。"""
        return {key: value.strip() for key, value in re.findall(r"([a-zA-Z_]+)=([^;]+)", detail)}

    def _suggest_actions(self, diagnosis: Diagnosis, upstream: dict) -> list:
        """按证据类型生成少量可解释命令，替代小模型自由编写 shell。

        命令模板只使用证据 id 和探针字段：这样做少一点“聪明”，但能消除
        编造路径、错配根因和高危命令三类风险，同时显著减少 Diagnoser 解码 token。
        """
        from sysdoctor_core.schemas import Action

        findings = {
            f"{tid}#{index}": item
            for tid, result in upstream.items()
            for index, item in enumerate(result.get("findings") or [])
        }
        commands: list = []
        seen = set()

        def add(cmd: str, purpose: str, cause_id: str) -> None:
            if cmd not in seen and len(commands) < 3:
                seen.add(cmd)
                commands.append(Action(cmd=cmd, purpose=purpose, for_=cause_id))

        for cause in diagnosis.root_causes:
            details = [findings[ref].get("detail", "") for ref in cause.findings if ref in findings]
            evidence = {eid for ref in cause.findings if ref in findings for eid in findings[ref].get("evidence") or []}
            fields = {}
            for detail in details:
                fields.update(self._fields(detail))

            unit = fields.get("unit") or fields.get("comm")
            mount = fields.get("mount")
            if any(eid.startswith("log:") for eid in evidence) and unit:
                add(f"journalctl -u {shlex.quote(unit)} -n 100 --no-pager", "核对高频错误日志", cause.id)
            if any(eid.startswith("disk:") for eid in evidence) and mount:
                add(f"df -h {shlex.quote(mount)}", "确认挂载点空间压力", cause.id)
            if any(eid.startswith("proc:") for eid in evidence) and unit:
                add(f"systemctl status {shlex.quote(unit)} --no-pager", "确认异常进程所属服务状态", cause.id)
            if "tcp:states" in evidence:
                add("ss -tan | grep -E 'CLOSE-WAIT|TIME-WAIT'", "核对 TCP 连接积压状态", cause.id)

        return commands

    def validate(self, diagnosis: Diagnosis, valid_refs: set[str]) -> Diagnosis:
        """删除无证据根因和悬空 action。

        这里宁可少报，也不能让“看起来完整但引用伪造”的诊断进入报告。
        """
        causes = []
        used_refs: set[str] = set()
        for cause in diagnosis.root_causes:
            refs = [ref for ref in cause.findings if ref in valid_refs]
            unique_refs = [ref for ref in refs if ref not in used_refs]
            if unique_refs:
                # 小模型常把同一证据既放进组合根因、又单独复述成一个根因。
                # 后出现的重复引用不含新事实，直接去掉；没有独有证据的重复根因整根删除。
                used_refs.update(unique_refs)
                causes.append(cause.model_copy(update={"findings": unique_refs}))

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
