"""StorageAnalyst —— 磁盘空间与 inode 分析智能体。"""

from sysdoctor_core import prompts
from sysdoctor_core.base import AnalystAgent


class StorageAnalyst(AnalystAgent):
    """消费 disk 任务，调用 sysprobe disk 并输出 Findings。"""

    SUB = "disk"
    CAP = "disk"
    # 导入时加载，缺失立即报错；禁止相对导入以兼容 AIOS importlib 加载
    SYSTEM = prompts.load_analyst("storage")
