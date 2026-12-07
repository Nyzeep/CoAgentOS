"""
NetworkAnalyst —— 网络端口与连接状态分析智能体。

它在系统里的位置：
    Planner 派一个 capability="network" 的任务 → 这个类收到消息
    → 调 sysprobe net 采集 → 交给模型解读 → 校验证据 → 结果进黑板并回信。

这个类只声明"我是谁"；采集、模型调用、证据护栏都复用 AnalystAgent。
这样做不是偷懒，而是把可变的角色知识和不变的操作系统式流程分开：
    变的是提示词和子命令；不变的是通信顺序、异常兜底、证据校验。
"""

from sysdoctor_core import prompts
# prompts：提示词加载器。避免在代码里拼相对路径。

from sysdoctor_core.base import AnalystAgent
# AnalystAgent：所有领域分析员共用的基类。


class NetworkAnalyst(AnalystAgent):
    """网络分析员：解读端口监听、连接状态和异常堆积。

    产出：Findings（写进黑板，供 Diagnoser 引用）
    消费：Planner 派的 task 消息
    """

    # sysprobe 的子命令名。网络探针输出 port:<端口> 与 tcp:states 两类证据。
    SUB = "net"

    # 能力标签。Planner 面向能力派活，DAG 不关心底层二进制叫什么。
    CAP = "network"

    # 导入时加载，缺文件立即失败。宁可启动时报错，也不要带病运行。
    SYSTEM = prompts.load("network")
