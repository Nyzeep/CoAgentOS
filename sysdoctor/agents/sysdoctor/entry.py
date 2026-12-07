"""SysDoctor 总控 agent：AIOS run-agent 的入口壳。"""

import time
from pathlib import Path

from sysdoctor_core.orchestrator import run_sysdoctor


class SysDoctor:
    """AIOS 只要求这个类能用名字构造，并实现 run(task_input)。"""

    def __init__(self, agent_name: str) -> None:
        self.name = agent_name

    def run(self, task_input: str) -> dict:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        trace = Path("runs") / "sysdoctor" / stamp / "trace.jsonl"
        return run_sysdoctor(task_input, trace_path=str(trace), max_parallel=4)
