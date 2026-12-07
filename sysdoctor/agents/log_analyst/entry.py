"""
LogAnalyst —— 日志模板分析智能体。

它在系统里的位置：
    Planner 派一个 capability="log" 的任务 → 这个类收到消息
    → 调 sysprobe log 采集 → 交给模型解读 → 校验证据 → 结果进黑板并回信。

日志 Analyst 和其他 Analyst 的代码路径完全一样，这是有意设计：
    Rust 探针已经把几十万行日志压缩成少量模板，Python 侧不需要再发明一套日志分析逻辑。
    小模型只解释"这些模板意味着什么"，不判断"多少次数算异常"。
"""

from sysdoctor_core import prompts
# prompts：提示词加载器。按仓库结构定位 prompts/log.txt。

from sysdoctor_core.base import AnalystAgent
# AnalystAgent：采集、分析、证据清洗的统一流水线。


class LogAnalyst(AnalystAgent):
    """日志分析员：解读压缩后的错误模板、次数、时间范围和来源服务。

    产出：Findings（写进黑板，供 Diagnoser 引用）
    消费：Planner 派的 task 消息
    """

    # sysprobe 的子命令名。回放模式下默认读 log.json；追问细节时会读 log@log_tN.json。
    SUB = "log"

    # 能力标签。必须和 schemas.Cap 完全一致，否则 DAG 会找不到能接任务的 agent。
    CAP = "log"

    # 导入时加载提示词，保证"文件缺失"和"模型行为异常"不会被混淆。
    SYSTEM = prompts.load("log")
