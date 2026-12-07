#!/usr/bin/env python3
"""
四 Analyst 并行波次测量入口。

它做的事情很窄，也很关键：
    用真实 Bus + DAG + 4 个 Analyst 线程，跑 resource/disk/network/log 四个子任务，
    记录 trace，输出总耗时、最大并发、依赖/交互检查结果。

为什么要单独有这个脚本：
    比赛的 20% 不是一句"我们并行了"就能证明，必须留下可复查的时间证据。
    这个入口把"同一批四个分析任务"固定下来，分别用 max_parallel=1 和 4 跑，
    再用 compare_parallel.py 对比，就是最直接的证据链。

示例：
    # 离线冒烟：不调用真实模型，只验证调度器和 trace 口径
    uv run python sysdoctor/eval/measure_wave.py --mock-llm-ms 200 --max-parallel 1 --trace /tmp/s.jsonl
    uv run python sysdoctor/eval/measure_wave.py --mock-llm-ms 200 --max-parallel 4 --trace /tmp/p.jsonl
    uv run python sysdoctor/eval/compare_parallel.py /tmp/s.jsonl /tmp/p.jsonl

    # 真实测量：去掉 --mock-llm-ms，让 Analyst 走 sysdoctor_core.llm 的模型链路
    uv run python sysdoctor/eval/measure_wave.py --max-parallel 4 --trace runs/wave-p4.jsonl
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

# pathlib.Path：面向对象的路径。/ 运算符拼接路径，比 os.path.join 更短，
# 但这里仍保留 os 给 sys.path 使用，保持和仓库其他测试/脚本一致。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.log_analyst.entry import LogAnalyst              # noqa: E402
from agents.network_analyst.entry import NetworkAnalyst      # noqa: E402
from agents.resource_analyst.entry import ResourceAnalyst    # noqa: E402
from agents.storage_analyst.entry import StorageAnalyst      # noqa: E402
from sysdoctor_core import base                              # noqa: E402
from sysdoctor_core.bus import Bus                           # noqa: E402
from sysdoctor_core.dag import run_dag                       # noqa: E402
from sysdoctor_core.schemas import CAPS, Findings            # noqa: E402
from sysdoctor_core.trace_eval import analyze_trace, check_requirements  # noqa: E402
from sysdoctor_core.trace_eval import load_trace             # noqa: E402

# capability -> (task_id, Agent 类, 默认 focus, 额外探针参数)
# 这张表就是"自动分配"的当前实现：Planner 还没接入前，先用静态能力路由把
# 子任务分派给正确工种。它故意保持很小，等 Planner 上线时只替换表的产生方式，
# 不替换 DAG/Bus/Analyst 这些底层机制。
WAVE = {
    "cpu_mem": ("t_resource", ResourceAnalyst, "检查 CPU、内存和异常进程", {}),
    "disk": ("t_disk", StorageAnalyst, "检查磁盘空间和 inode 使用率", {}),
    "network": ("t_network", NetworkAnalyst, "检查端口监听和 TCP 连接状态", {}),
    "log": ("t_log", LogAnalyst, "检查近期高频错误日志", {"since": "2h"}),
}


def install_mock_llm(delay_ms: float) -> None:
    """把 base.chat_json 临时换成固定延迟的假模型。

    这是有意使用的 Python"黑魔法"：monkey patch（猴子补丁）。
    它不修改磁盘上的代码，只改当前进程里的函数引用；适合冒烟测试，
    因为我们要验证的是 DAG/Bus 是否真的并发，而不是模型答案质量。

    ⚠️ 只要传了 --mock-llm-ms，输出就必须标成 simulated=true，
    不能拿这个数字冒充真实 LLM 性能。
    """

    def fake_chat_json(agent_name, system, user, schema, **kwargs):
        """假模型：睡固定时间后返回一个空 Findings。

        参数名故意保持和真 chat_json 一致；不用的参数通过函数签名吸收，
        这能让补丁对调用方完全透明。
        """
        _ = agent_name, system, user, kwargs
        time.sleep(delay_ms / 1000.0)
        if schema is not Findings:
            raise TypeError(f"mock 只支持 Findings，收到 {schema}")
        return Findings(status="ok", findings=[])

    base.chat_json = fake_chat_json


def run_wave(args) -> dict:
    """执行一次四 Analyst 波次，返回可 JSON 序列化的汇总。"""
    if args.mock_llm_ms is not None:
        install_mock_llm(args.mock_llm_ms)

    trace_path = Path(args.trace)
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    bus = Bus(str(trace_path))

    agents = {
        cap: cls(f"{cls.__name__.removesuffix('Analyst').lower()}_analyst", bus)
        for cap, (_, cls, _, _) in WAVE.items()
    }
    # removesuffix 是 Python 3.9+ 的字符串语法糖：去掉结尾，不存在也不报错。
    # 这里让类名和包名保持同源，少维护一份重复映射。

    tasks = {
        task_id: {
            "capability": cap,
            "depends_on": [],
            "focus": focus,
            **extra,
        }
        for cap, (task_id, _, focus, extra) in WAVE.items()
    }

    def execute(task: dict) -> dict:
        """DAG worker：把一个子任务通过 Bus 派给对应 Analyst。

        run_dag 只负责"什么时候能跑"；这里负责"派给谁跑"。
        这就是调度与分工的分离，也是 agent OS 里很关键的一层抽象。
        """
        cap = task["capability"]
        agent = agents[cap]

        bus.log(
            "assign",
            task=task["id"],
            capability=cap,
            agent=agent.name,
            mode="capability_static",
        )

        reply = bus.ask(
            "planner",
            agent.name,
            "task",
            {
                "task_id": task["id"],
                "focus": task.get("focus", ""),
                **{
                    key: task[key]
                    for key in ("target", "since")
                    if key in task
                },
            },
            timeout=args.timeout,
        )

        stored = bus.get_result(task["id"]) or {}
        status = stored.get("status", reply.body.get("status", "failed"))
        return {"status": "ok" if status == "ok" else "failed"}

    states: dict = {}
    try:
        for agent in agents.values():
            agent.start()

        bus.log(
            "run_start",
            mode="analyst_wave",
            max_parallel=args.max_parallel,
            simulated=args.mock_llm_ms is not None,
        )
        states = run_dag(tasks, execute, bus=bus, max_parallel=args.max_parallel, known_caps=CAPS)
        bus.log("run_end", states=states)
    finally:
        # finally 保证真实模型超时、Ctrl-C 或 DAG 异常时也会尽量停车。
        # 顺序先 stop 再 close：否则 agent 线程退出时可能往已关闭的 trace 写。
        for agent in agents.values():
            agent.stop(wait=0.5)
        bus.close()

    events = load_trace(str(trace_path))
    checks = check_requirements(events)
    summary = analyze_trace(events)
    summary.update(
        {
            "trace": str(trace_path),
            "max_parallel": args.max_parallel,
            "simulated": args.mock_llm_ms is not None,
            "mock_llm_ms": args.mock_llm_ms,
            "states": states,
            "requirements_passed": all(item.passed for item in checks),
            "checks": [item.__dict__ for item in checks],
        }
    )
    return summary


def main() -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="测量 SysDoctor 四 Analyst 波次的串/并行耗时")
    parser.add_argument("--trace", default="runs/sysdoctor/wave.trace.jsonl", help="trace 输出路径")
    parser.add_argument("--max-parallel", type=int, default=4, help="DAG 最大并发数；串行基线用 1")
    parser.add_argument("--timeout", type=float, default=120.0, help="单次 Analyst 请求超时秒数")
    parser.add_argument("--mock-llm-ms", type=float, default=None, help="用固定延迟假模型做离线冒烟")
    parser.add_argument("--out", default=None, help="可选：把 summary JSON 写到指定路径")
    parser.add_argument("--json", action="store_true", help="只输出机器可读 JSON")
    args = parser.parse_args()

    summary = run_wave(args)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"trace: {summary['trace']}")
        print(f"任务状态: {summary['states']}")
        print(f"总耗时: {summary['duration_ms']:.1f} ms")
        print(f"最大并发: {summary['peak_parallel']}")
        print(f"双向交互类型对: {summary['interaction_pair_count']}")
        print(f"赛题硬指标: {'PASS' if summary['requirements_passed'] else 'FAIL'}")
        if summary["simulated"]:
            print("注意: 本次使用 mock LLM，只能证明调度并发，不能作为真实性能数据")

    return 0 if all(state == "done" for state in summary["states"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
