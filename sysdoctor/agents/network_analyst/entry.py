"""NetworkAnalyst —— 端口监听与 TCP 连接状态分析智能体。"""

from sysdoctor_core import prompts
from sysdoctor_core.base import AnalystAgent


class NetworkAnalyst(AnalystAgent):
    """消费 network 任务，调用 sysprobe net 并输出 Findings。"""

    SUB = "net"
    CAP = "network"
    SYSTEM = prompts.load_analyst("network")
