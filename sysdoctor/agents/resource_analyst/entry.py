"""
ResourceAnalyst —— CPU / 内存 / 进程分析智能体。

它在系统里的位置：
    Planner 派一个 capability="cpu_mem" 的任务 → 这个类收到消息
    → 调 sysprobe resource 采集 → 交给模型解读 → 校验证据 → 结果进黑板并回信。

这个文件故意只剩"角色配置"：
    采集、提示词渲染、模型重试、证据剔除、黑板/回信顺序全部复用 AnalystAgent。
    不在子类里重写这些逻辑，是为了避免 4 个 Analyst 慢慢长出 4 套相似但不完全一致的行为。

⚠️ 这个文件会被 AIOS 用 importlib 按**文件路径**单独加载，
所以不能写 `from ..base import ...` 这种相对导入。
"""

from sysdoctor_core import prompts
# prompts：提示词加载器。它按 __file__ 反推仓库位置，保证 run-agent 从任何目录启动都能找到文件。

from sysdoctor_core.base import AnalystAgent
# AnalystAgent：分析者基类。这里复用它的完整流水线，不重复造轮子。


class ResourceAnalyst(AnalystAgent):
    """资源分析员：解读 CPU、内存、进程和 systemd 重启证据。

    产出：Findings（写进黑板，供 Diagnoser 引用）
    消费：Planner 派的 task 消息
    """

    # Rust 探针的子命令名。写错会被 client.probe 拒收，所以测试会锁定这个值。
    SUB = "resource"

    # 能力标签。必须和 schemas.Cap 里的 "cpu_mem" 完全一致；
    # 这个标签看起来不像子命令名，是因为 planner 面向"能力"派活，不面向"二进制参数"派活。
    CAP = "cpu_mem"

    # 导入时立刻加载提示词：文件缺失要在启动阶段爆炸，
    # 而不是等模型第一次回答时才发现角色设定为空。
    SYSTEM = prompts.load("resource")
