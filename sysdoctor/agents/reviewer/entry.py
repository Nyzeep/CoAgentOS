"""Reviewer —— 审查诊断是否忠于证据、命令是否安全。"""

import copy
from concurrent.futures import ThreadPoolExecutor

# copy：标准库浅拷贝工具；这里用 deepcopy 防止审查阶段改写黑板里的原始诊断对象。
# ThreadPoolExecutor：标准库线程池；多条建议命令的 guard 是互相独立的短子进程，
# 并行启动可以把“逐条等子进程返回”的串行尾部压到最慢一条的启动耗时。
# 结果顺序由 pool.map 保证与输入一致，报告不会因线程完成先后而抖动。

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

        # P3 的后半段：审查结论必须回到 Diagnoser，由它合并进最终诊断。
        # 为什么用 2 秒超时：这一步只是黑板合并，不调模型；Diagnoser 若卡住，
        # 不能让整次巡检因为一次握手多等 120 秒。失败只记日志，报告照常出。
        diagnoser = next(
            (name for name, caps in self.registry.items() if "diagnose" in caps),
            "diagnoser",
        )
        if diagnoser in self.bus.inbox:
            try:
                self.bus.ask(
                    self.name,
                    diagnoser,
                    "approve",
                    {"notes": all_issues},
                    timeout=2.0,
                )
            except Exception as exc:  # noqa: BLE001 —— 审查已完成，握手失败不应回滚结论
                self.bus.log("review_approve_failed", err=str(exc)[:200])

        out = review.model_dump()
        out.update({"status": "ok", "issues": all_issues})
        return out

    def sanitize_actions(self, diagnosis: dict) -> tuple[dict, list[dict]]:
        """用 sysprobe guard 检查命令；deny 直接删除，confirm 明确标注。

        diagnosis : 黑板里的诊断字典；其中 actions 会被过滤并写入 risk 字段。
        返回      : (清洗后的诊断字典, 审查问题列表)。

        为什么并行跑 guard：一次诊断通常有 3~5 条命令，每条 guard 都要启动一次
        sysprobe 子进程；串行时约 20ms 是当前整条链路里唯一明显大于 1ms 的串行尾部。
        这些命令互不依赖，交给线程池后只付最慢一条的等待时间；pool.map 按输入顺序
        返回，kept 和 issues 仍保持原始命令顺序，报告与验收脚本口径不变。
        """
        issues: list[dict] = []
        kept = []
        actions = diagnosis.get("actions") or []
        if not actions:
            diagnosis["actions"] = kept
            return diagnosis, issues

        def cmd_of(action: object) -> str:
            """取出可执行命令文本；非字符串/空白都按不可审查处理。"""
            if not isinstance(action, dict):
                return ""
            cmd = action.get("cmd", "")
            return cmd.strip() if isinstance(cmd, str) else ""

        def guard_cmd(cmd: str) -> dict:
            """检查单条命令；工具层约定失败返回 {"error": ...}，这里再兜一层异常。"""
            try:
                verdict = client.guard(cmd)
            except Exception as exc:  # noqa: BLE001 —— 单条失败不能拖垮整次审查
                return {"error": str(exc)[:200]}
            return verdict if isinstance(verdict, dict) else {"error": f"guard 返回非法结果 {type(verdict).__name__}"}

        # 同一命令只检查一次：guard 是纯函数，重复 action 不重复起子进程。
        # 用 dict.fromkeys 保持首次出现顺序，结果再按原始 action 顺序消费。
        cmds = [cmd_of(action) for action in actions]
        unique_cmds = list(dict.fromkeys(cmd for cmd in cmds if cmd))
        if len(unique_cmds) <= 1:
            verdict_by_cmd = {unique_cmds[0]: guard_cmd(unique_cmds[0])} if unique_cmds else {}
        else:
            # 上限 8：覆盖一次诊断常见命令数，不把 5 条命令拆成 4+1 两波。
            with ThreadPoolExecutor(
                max_workers=min(8, len(unique_cmds)),
                thread_name_prefix="GuardCheck",
            ) as pool:
                verdict_by_cmd = dict(zip(unique_cmds, pool.map(guard_cmd, unique_cmds)))

        for index, action in enumerate(actions):
            # target 仍用原始 actions 下标：下游报告/验收按原始建议列表定位。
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
                # 与 Rust guard“失败即关闭”保持一致：未知等级不能默认当 safe。
                action["risk"] = "unverified"
                issues.append({"target": f"actions[{index}]", "problem": f"guard 返回未知风险等级：{level!r}", "suggest": "人工核对后再执行"})
            kept.append(action)

        diagnosis["actions"] = kept
        return diagnosis, issues
