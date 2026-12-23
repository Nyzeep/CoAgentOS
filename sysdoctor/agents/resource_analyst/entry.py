"""ResourceAnalyst —— CPU、内存与进程分析智能体。"""

from sysdoctor_core import prompts
from sysdoctor_core.base import AnalystAgent


class ResourceAnalyst(AnalystAgent):
    """消费 cpu_mem 任务，调用 sysprobe resource 并输出 Findings。"""

    SUB = "resource"
    CAP = "cpu_mem"
    SYSTEM = prompts.load_analyst("resource")
