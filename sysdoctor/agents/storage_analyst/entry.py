"""
StorageAnalyst —— 磁盘分析智能体。

它在系统里的位置：
    Planner 派一个 capability="disk" 的任务 → 这个类收到消息
    → 调 sysprobe disk 采集 → 交给模型解读 → 校验证据 → 结果进黑板并回信。

本文件只有 4 行是"这个角色专属"的配置，其余逻辑全在 AnalystAgent 基类里。
这样 4 个 Analyst 的差异被压到最小：改子命令、改能力标签、换提示词即可。

⚠️ 这个文件会被 AIOS 用 importlib 按**文件路径**单独加载
（见 Cerebrum/cerebrum/manager/agent.py 的 load_agent），
所以：
    - 只能用装在环境里的包（sysdoctor_core、tools.*）；
    - 不能写 `from ..base import ...` 这种相对导入，加载时会报错。
"""

from sysdoctor_core import prompts
# prompts：提示词加载器。按 __file__ 反推仓库位置读 prompts/<名字>.txt，
# 不依赖"从哪个目录启动"，因为 run-agent 的工作目录是外部决定的。

from sysdoctor_core.base import AnalystAgent
# AnalystAgent：分析者基类，已经把"采集 → 解读 → 证据校验 → 写黑板"串好了。
# 这个文件只需要声明"我是谁、我用哪个子命令、我按哪份提示词说话"。


class StorageAnalyst(AnalystAgent):
    """磁盘分析员：解读 sysprobe disk 的输出，产出磁盘相关的 Finding。

    产出：Findings（写进黑板，供 Diagnoser 引用）
    消费：Planner 派的 task 消息
    """

    # sysprobe 的子命令名。必须和 client.SUBS 里的一致，
    # 写错的话基类调 probe 时会直接拿到 {"error": "未知子命令 disk"}。
    SUB = "disk"

    # 能力标签。DAG 调度时靠它把 disk 类任务派给这个智能体，
    # 必须和 schemas.Cap 里的字面量完全一致（拼错不会被类型检查拦住，
    # 但会导致任务永远没人接）。
    CAP = "disk"

    # 系统提示词。在**导入时**就读成字符串：
    # 好处是提示词文件缺失会立刻报错，而不是等到第一次调用模型才发现，
    # 那种情况下模型会"没有角色设定"地乱答，很难追查。
    SYSTEM = prompts.load("storage")
