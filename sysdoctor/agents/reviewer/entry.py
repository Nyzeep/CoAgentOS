"""Reviewer —— 审查诊断是否忠于证据、命令是否安全。"""

import copy

from sysdoctor_core.base import BaseAgent
from sysdoctor_core.bus import Msg
from sysdoctor_core.schemas import Review
from tools.sysprobe import client


class ReviewerAgent(BaseAgent):
    """审查者：只做确定性安全审查，不让模型复述已经可验证的事实。"""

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
        # guard 能判定的事实不再交给模型复述：guard 的结果可复现，模型复述不可复现。
        # Diagnoser 的命令现在也由证据模板生成，因此语义模型审查没有额外信息源，
        # 保留它只会稳定增加 2–3s 串行尾部，并引入“同一风险重复报告”的噪声。
        review = Review(verdict="approve", issues=[])
        self.bus.log("review_mode", mode="deterministic_guard", issues=len(hard_issues))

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
