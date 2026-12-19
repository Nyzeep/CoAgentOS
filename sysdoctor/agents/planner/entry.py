"""Planner —— 父智能体，负责拆任务、派任务、驱动 DAG。

它是“父”的原因不是它能直接访问子智能体内存，而是：
    子 Analyst 的生命周期由总控统一管理，任务分配和依赖顺序由 Planner 决定；
    子智能体只对自己的领域负责，不决定全局流程。
"""

import json
import os

from sysdoctor_core import prompts
from sysdoctor_core.base import BaseAgent
from sysdoctor_core.bus import Msg
from sysdoctor_core.dag import run_dag
from sysdoctor_core.llm import chat_json
from sysdoctor_core.schemas import CAPS, Plan

# 能力 -> (固定任务 id, 默认执行者)。固定 id 让下游引用和 trace 都稳定；
# 默认执行者只是 registry 缺失时的兜底，正常运行以 config.json 的 capabilities 为准。
ANALYSTS = {
    "cpu_mem": ("t_resource", "resource_analyst"),
    "disk": ("t_disk", "storage_analyst"),
    "network": ("t_network", "network_analyst"),
    "log": ("t_log", "log_analyst"),
}
INTERNAL_CAPS = {"diagnose", "review", "report"}
ALL_CAPS = frozenset(CAPS | INTERNAL_CAPS)
DEFAULT_INTERNAL = {"diagnose": "diagnoser", "review": "reviewer", "report": "reporter"}

# 固定四领域首轮扫描是确定性控制流，默认不浪费一次模型调用。
# SD_PLANNER_LLM=1 时仍会让同一个 Qwen3 提炼 focus，用于对照展示。
USE_LLM_PLAN = os.getenv("SD_PLANNER_LLM", "0") == "1"


class PlannerAgent(BaseAgent):
    """把用户问题拆成 4 路并行分析，并固定接上诊断、审查、报告节点。"""

    SYSTEM = prompts.load("planner")

    def __init__(self, name: str, bus=None, **kwargs) -> None:
        super().__init__(name, bus, **kwargs)
        # registry 由总控在启动前填入：agent 名 -> capabilities 列表。
        # 用普通 dict 即可；启动后只读，不在多线程里写。
        self.registry: dict[str, list[str]] = {}

    def handle(self, msg: Msg) -> dict:
        if msg.kind != "job":
            return {"status": "failed", "need": f"Planner 只处理 job，收到 {msg.kind}"}

        question = str(msg.body.get("question", "")).strip()
        if not question:
            return {"status": "failed", "need": "job 缺少 question"}

        self.question = question
        self.log_since = str(msg.body.get("log_since", "")).strip()
        tasks = self.make_plan(question, msg.body.get("brief", {}))
        max_parallel = int(msg.body.get("max_parallel", 4))
        states = run_dag(tasks, self.execute, bus=self.bus, max_parallel=max_parallel, known_caps=ALL_CAPS)

        # 单个 Analyst 失败时仍允许出部分报告；但不能让 Reporter 的兜底模板
        # 把 Diagnoser/Reviewer 失败掩盖成“正确完成”。job=ok 只表示关键链
        # （诊断、审查、报告）都成功；覆盖不完整由 partial 单独表达。
        report = self.bus.get_result("t_report") or {}
        diagnosis = self.bus.get_result("t_diag") or {}
        review = self.bus.get_result("t_review") or {}
        partial = any(state != "done" for state in states.values())
        return {
            "status": self._job_status(diagnosis, review, report),
            "states": states,
            "report": report,
            "partial": partial,
        }

    @staticmethod
    def _job_status(diagnosis: dict, review: dict, report: dict) -> str:
        """关键诊断链全部成功才算 ok；兜底报告不能反证诊断成功。"""
        critical_ok = (
            diagnosis.get("status") == "ok"
            and review.get("status") == "ok"
            and report.get("status") == "ok"
            and bool(report.get("markdown"))
        )
        return "ok" if critical_ok else "failed"

    def make_plan(self, question: str, brief: dict) -> dict:
        """生成并规范化计划。

        模型只负责从用户问题里提炼 focus；能力、id、依赖骨架由代码固定。
        这样做是有意收窄自由度：8B 模型不适合同时决定“用哪些能力”和“图怎么连”，
        而这 4 个领域本来就覆盖了 Linux 故障诊断的第一波事实采集。
        """
        focuses = {cap: "" for cap in ANALYSTS}
        if USE_LLM_PLAN:
            # 确定性计划不需要 brief；只有真的要调模型拆任务时才起探针，
            # 避免默认链路在关键路径上白付一次 sysprobe 子进程。
            if not brief:
                try:
                    from tools.sysprobe import client
                    fetched = client.brief()
                    # client.probe 已把失败转成 {"error": ...} 字典而不是抛异常，
                    # 因此必须显式检查，不能把错误对象当“主机概况”塞进提示词。
                    if isinstance(fetched, dict) and "error" not in fetched:
                        brief = fetched
                    else:
                        err = fetched.get("error") if isinstance(fetched, dict) else fetched
                        self.bus.log("plan_brief_failed", err=str(err)[:200])
                        brief = {}
                except Exception as exc:  # noqa: BLE001 —— 概况缺失时仍可让模型基于问题规划
                    self.bus.log("plan_brief_failed", err=str(exc)[:200])
                    brief = {}
            user = f"【用户问题】{question}\n【主机概况】{json.dumps(brief, ensure_ascii=False)}"
            try:
                plan = chat_json(self.name, self.SYSTEM, user, Plan, temperature=0.0, max_tokens=500, retries=1)
                focuses.update(
                    (item.capability, item.focus[:200])
                    for item in plan.subtasks
                    if item.capability in focuses
                )
            except Exception as exc:
                # 规划失败不等于诊断失败：四领域全量扫描是保守兜底，且不编造任何事实。
                self.bus.log("plan_fallback", err=str(exc)[:200])
        else:
            self.bus.log("plan_mode", mode="deterministic_wave", tasks=len(ANALYSTS))

        tasks = {
            task_id: {"capability": cap, "depends_on": [], "focus": focuses[cap]}
            for cap, (task_id, _) in ANALYSTS.items()
        }
        if getattr(self, "log_since", ""):
            # 日志窗口属于采集口径，不让模型决定。只有 log 子命令接受 since；
            # 直接放进任务体后，AnalystAgent 的参数白名单会把它透传给 sysprobe。
            tasks["t_log"]["since"] = self.log_since
        analysis_ids = list(tasks)
        # 依赖策略（和 docs/SysDoctor.md 4.5 的“失败处理”对齐）：
        #   t_diag   软依赖：某个领域失败时，仍用剩余 >=2 个领域出诊断；
        #   t_review 硬依赖：没有成功诊断就没有可审查对象，直接跳过；
        #   t_report 软依赖：审查被跳过/失败时仍要出报告，并写明未通过原因。
        # 如果三个节点都写成 hard=True，一次探针失败会让整条链 skipped，
        # 最终连报告都没有——这会让“部分成功”看起来像“全盘失败”。
        tasks["t_diag"] = {"capability": "diagnose", "depends_on": analysis_ids}
        tasks["t_review"] = {"capability": "review", "depends_on": ["t_diag"], "hard": True}
        tasks["t_report"] = {"capability": "report", "depends_on": ["t_review"]}
        return tasks

    def execute(self, task: dict) -> dict:
        """run_dag 的执行函数：按能力自动分派给子智能体。"""
        agent = self.dispatch(task)
        upstream = {dep: self.bus.get_result(dep) for dep in task.get("depends_on", [])}
        # run_dag 给的字段叫 id，而 BaseAgent 用 task_id 决定"结果是否进黑板"。
        # 两个名字都保留：id 是 DAG 节点名，task_id 是黑板键；少后者会导致下游读到空黑板。
        body = {**task, "task_id": task["id"], "upstream": upstream, "question": getattr(self, "question", "")}
        reply = self.bus.ask(self.name, agent, "task", body, timeout=self.timeout)
        result = self.bus.get_result(task["id"]) or reply.body
        return {"status": "ok" if result.get("status") == "ok" else "failed"}

    def dispatch(self, task: dict) -> str:
        """按 capability 选择执行者，并写 assign 证据。"""
        cap = task["capability"]
        candidates = [name for name, caps in self.registry.items() if cap in caps]
        if not candidates:
            fallback = ANALYSTS.get(cap, (None, DEFAULT_INTERNAL.get(cap)))[1]
            candidates = [fallback] if fallback else []
        if not candidates:
            raise LookupError(f"没有智能体声明能力 {cap}")

        # sorted 让选择确定性；当前每种能力只有一个实现，负载均衡还没有意义。
        agent = sorted(candidates)[0]
        self.bus.log("assign", task=task["id"], capability=cap, agent=agent, mode="capability")
        return agent
