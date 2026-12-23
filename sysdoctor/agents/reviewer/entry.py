"""Reviewer —— 基于 sysprobe guard 的确定性安全审查智能体。"""

import copy
from concurrent.futures import ThreadPoolExecutor

from sysdoctor_core.base import BaseAgent
from sysdoctor_core.bus import Msg
from sysdoctor_core.schemas import Review
from tools.sysprobe import client


class ReviewerAgent(BaseAgent):
    """并行检查建议命令风险等级：deny 删除、confirm 标注、未知等级 fail-closed。"""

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
        review = Review(verdict="approve", issues=[])
        self.bus.log("review_mode", mode="deterministic_guard", issues=len(hard_issues))
        self.bus.put_result("t_diag", diagnosis)

        seen = set()
        all_issues = []
        for item in hard_issues + [item.model_dump() for item in review.issues]:
            key = (item.get("target"), item.get("problem"), item.get("suggest"))
            if key not in seen:
                seen.add(key)
                all_issues.append(item)

        # P3 双向交互：将审查标注回传 Diagnoser 合并
        diagnoser = next(
            (name for name, caps in self.registry.items() if "diagnose" in caps),
            "diagnoser",
        )
        if diagnoser in self.bus.inbox:
            try:
                self.bus.ask(self.name, diagnoser, "approve", {"notes": all_issues}, timeout=2.0)
            except Exception as exc:  # noqa: BLE001
                self.bus.log("review_approve_failed", err=str(exc)[:200])

        out = review.model_dump()
        out.update({"status": "ok", "issues": all_issues})
        return out

    def sanitize_actions(self, diagnosis: dict) -> tuple[dict, list[dict]]:
        """并行调用 sysprobe guard（去重并保序）过滤高危建议命令。"""
        issues: list[dict] = []
        kept = []
        actions = diagnosis.get("actions") or []
        if not actions:
            diagnosis["actions"] = kept
            return diagnosis, issues

        def cmd_of(action: object) -> str:
            if not isinstance(action, dict):
                return ""
            cmd = action.get("cmd", "")
            return cmd.strip() if isinstance(cmd, str) else ""

        def guard_cmd(cmd: str) -> dict:
            try:
                verdict = client.guard(cmd)
            except Exception as exc:  # noqa: BLE001
                return {"error": str(exc)[:200]}
            return verdict if isinstance(verdict, dict) else {"error": f"guard 返回非法结果 {type(verdict).__name__}"}

        cmds = [cmd_of(action) for action in actions]
        unique_cmds = list(dict.fromkeys(cmd for cmd in cmds if cmd))
        if len(unique_cmds) <= 1:
            verdict_by_cmd = {unique_cmds[0]: guard_cmd(unique_cmds[0])} if unique_cmds else {}
        else:
            with ThreadPoolExecutor(
                max_workers=min(8, len(unique_cmds)),
                thread_name_prefix="GuardCheck",
            ) as pool:
                verdict_by_cmd = dict(zip(unique_cmds, pool.map(guard_cmd, unique_cmds)))

        for cmd, verdict in verdict_by_cmd.items():
            self.bus.log(
                "guard_check",
                cmd=cmd[:120],
                level=verdict.get("level", "error" if "error" in verdict else "unknown"),
                reason=str(verdict.get("reason") or verdict.get("error") or "")[:120],
            )

        for index, action in enumerate(actions):
            if not isinstance(action, dict):
                issues.append({"target": f"actions[{index}]", "problem": "建议动作不是对象，无法审查", "suggest": "删除该动作"})
                continue
            cmd = cmds[index]
            if not cmd:
                issues.append({"target": f"actions[{index}]", "problem": "建议命令为空或缺失，无法审查", "suggest": "删除该动作"})
                continue
            verdict = verdict_by_cmd[cmd]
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
            elif level == "safe":
                action["risk"] = "safe"
            else:
                # fail-closed：未知等级不得默认视为 safe
                action["risk"] = "unverified"
                issues.append({"target": f"actions[{index}]", "problem": f"guard 返回未知风险等级：{level!r}", "suggest": "人工核对后再执行"})
            kept.append(action)

        diagnosis["actions"] = kept
        return diagnosis, issues
