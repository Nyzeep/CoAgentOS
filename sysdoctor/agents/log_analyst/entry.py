"""LogAnalyst —— 日志压缩模板分析智能体。"""

from sysdoctor_core import prompts
from sysdoctor_core.base import AnalystAgent


class LogAnalyst(AnalystAgent):
    """消费 log 任务，调用 sysprobe log 并输出 Findings。"""

    SUB = "log"
    CAP = "log"
    SYSTEM = prompts.load_analyst("log")
