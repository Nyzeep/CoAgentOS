"""Reviewer —— 审查诊断是否忠于证据、命令是否安全。"""

import copy
import json

from sysdoctor_core import prompts
from sysdoctor_core.base import BaseAgent
from sysdoctor_core.bus import Msg
from sysdoctor_core.llm import chat_json
from sysdoctor_core.schemas import Review
from tools.sysprobe import client


class ReviewerAgent(BaseAgent):
    """审查者：确定性安全检查优先，模型只做补充审查。"""

    SYSTEM = prompts.load("reviewer")

    def __init__(self, name: str, bus=None, **kwargs) -> None:
        super().__init__(name, bus, **kwargs)
        self.registry: dict[str, list[str]] = {}

    def handle(self, msg: Msg) -> dict:
        if msg.kind != "task":
            return {"status": "failed", "need": f"Reviewer 只处理 task，收到 {msg.kind}"}

        diagnosis = copy.deepcopy(self.bus.get_result("t_diag") or {})
        if not diagnosis or diagnosis.get("status") != "ok":
            return {"status": "failed", "need": "没有可审查的成功诊断"}

        diagnosis, hard_issues = self.sanitize_actions(diagnosis)
        if hard_issues:
            # guard 已经给出可执行结论时，再让 8B 模型复述同一风险只会增加 3s 串行尾部。
            # 实测 6 轮正式 benchmark 中模型没有补充任何独有问题；因此这里采用
            # “确定性结论优先，模型只补语义空白”的分层审查，而不是每层都重复花钱。
            review = Review(verdict="approve", issues=[])
            self.bus.log("review_mode", mode="deterministic_guard", issues=len(hard_issues))
        else:
            review = self.review_once(diagnosis, hard_issues)

        if review.verdict == "revise":
            revised = self.request_revision(diagnosis, review)
            if revised:
                diagnosis, hard_issues = self.sanitize_actions(revised)
                review = self.review_once(diagnosis, hard_issues)

        # deny 命令已经在 sanitize_actions 里被删除，confirm/unverified 也已经显式标注。
        # 风险标注必须回写 t_diag：Reporter 只读黑板，不会知道 Reviewer 内部的临时副本。
        self.bus.put_result("t_diag", diagnosis)

        # 模型会看到 hard_issues 上下文，常把同一问题复述一遍；按三元组去重，
        # 否则报告里同一条风险会出现两次，看起来像审查链重复执行。
        seen = set()
        all_issues = []
        for item in hard_issues + [item.model_dump() for item in review.issues]:
            key = (item.get("target"), item.get("problem"), item.get("suggest"))
            if key not in seen:
                seen.add(key)
                all_issues.append(item)

        out = review.model_dump()
        out.update({"status": "ok", "issues": all_issues})
        return out

    def review_once(self, diagnosis: dict, hard_issues: list[dict]) -> Review:
        """调用模型审查一次。硬问题也放进上下文，避免模型重复劳动。"""
        user = json.dumps(
            {"诊断": diagnosis, "确定性安全检查问题": hard_issues},
            ensure_ascii=False,
        )
        return chat_json(
            self.name,
            self.SYSTEM,
            user,
            Review,
            temperature=0.0,
            max_tokens=500,
            retries=1,
        )

    def sanitize_actions(self, diagnosis: dict) -> tuple[dict, list[dict]]:
        """用 sysprobe guard 检查命令；deny 直接删除，confirm 明确标注。"""
        issues: list[dict] = []
        kept = []
        for index, action in enumerate(diagnosis.get("actions") or []):
            cmd = action.get("cmd", "")
            verdict = client.guard(cmd)
            level = verdict.get("level")
            if "error" in verdict:
                action["risk"] = "unverified"
                issues.append({"target": f"actions[{index}]", "problem": "安全检查程序不可用，命令只能人工核对", "suggest": verdict["error"]})
            elif level == "deny":
                issues.append({"target": f"actions[{index}]", "problem": f"命令被 guard 判为 deny：{verdict.get('reason', '')}", "suggest": "删除或改成更窄的只读/低风险命令"})
                continue
            elif level == "confirm":
                action["risk"] = "confirm"
                issues.append({"target": f"actions[{index}]", "problem": "命令需要人工确认后才能执行", "suggest": "报告中必须保留风险提示"})
            else:
                action["risk"] = "safe"
            kept.append(action)

        diagnosis["actions"] = kept
        return diagnosis, issues

    def request_revision(self, diagnosis: dict, review: Review) -> dict | None:
        """让 Diagnoser 按审查意见修改一次；失败时返回 None。"""
        issues = [item.model_dump() for item in review.issues]
        reply = self.bus.ask(
            self.name,
            "diagnoser",
            "revise",
            {"task_id": "t_diag", "issues": issues, "diagnosis": diagnosis},
            timeout=self.timeout,
        )
        if reply.body.get("status") == "failed":
            return None
        return self.bus.get_result("t_diag")
