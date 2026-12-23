#!/usr/bin/env python3
"""
赛题硬性要求检查器。

用法：
    uv run python sysdoctor/eval/check_requirements.py runs/s8/parallel.trace.jsonl

输出：
    每一项一行 [PASS]/[FAIL]；有任何 FAIL 时退出码为 1。
    退出码也给 CI 用：人不一定要看输出，脚本能直接失败。

真正的评分逻辑在 sysdoctor_core.trace_eval；这里只做参数解析和打印。
这样以后要把结果塞进报告生成器时，不需要解析命令行文本。
"""

import argparse
import os
import sys

# argparse：标准库命令行解析器。比手工读 sys.argv 多一点模板代码，
# 但能自动生成 --help，参数错误时也会给出统一提示。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 允许从仓库根目录直接运行本文件：把 sysdoctor/ 放进模块搜索路径。
# 真实包安装后这行是冗余的，但对学生手工跑脚本非常省事。

from sysdoctor_core.trace_eval import check_requirements, load_trace  # noqa: E402


def main() -> int:
    """命令行入口。返回退出码，而不是直接 sys.exit，方便测试。"""
    parser = argparse.ArgumentParser(description="检查 SysDoctor trace 是否满足赛题硬性要求")
    parser.add_argument("trace", help="JSONL trace 文件路径")
    parser.add_argument("--min-agent-types", type=int, default=4, help="最少智能体类型数")
    parser.add_argument("--min-parallel", type=int, default=4, help="最少并行子任务数")
    parser.add_argument("--min-pairs", type=int, default=3, help="最少双向交互类型对")
    parser.add_argument("--min-assignments", type=int, default=4, help="最少自动分配记录数")
    parser.add_argument("--expect-task", action="append", default=None, help="要求进入 done 终态的任务 id，可重复传入")
    parser.add_argument("--allow-incomplete", action="store_true", help="允许存在未达到 done 终态的任务")
    args = parser.parse_args()

    results = check_requirements(
        load_trace(args.trace),
        min_agent_types=args.min_agent_types,
        min_parallel=args.min_parallel,
        min_pairs=args.min_pairs,
        min_assignments=args.min_assignments,
        expected_tasks=args.expect_task,
        require_all_done=not args.allow_incomplete,
    )

    for item in results:
        mark = "PASS" if item.passed else "FAIL"
        print(f"[{mark}] {item.name}: {item.detail}")

    # any(...) 是短路生成器：遇到第一个失败就停，不用先构造完整列表。
    return 0 if all(item.passed for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
