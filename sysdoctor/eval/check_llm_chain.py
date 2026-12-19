#!/usr/bin/env python3
"""
LLM 调用链路体检入口。

用法：

    # 只验端点（同事发来一个地址，先判断它还能不能用）
    uv run python sysdoctor/eval/check_llm_chain.py \
        --base-url https://xxx.trycloudflare.com/v1 \
        --api-key dcef... --model qwen3.5-9b

    # 端点 + 内核 + 项目层，并输出"直连 vs 经内核"的耗时对比
    uv run python sysdoctor/eval/check_llm_chain.py \
        --base-url https://xxx.trycloudflare.com/v1 \
        --api-key dcef... --model qwen3.5-9b \
        --kernel-url http://127.0.0.1:8000

    # 什么都不传：按环境变量 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL / CEREBRUM_KERNEL_URL 走
    uv run python sysdoctor/eval/check_llm_chain.py

输出：

    每项一行 [PASS]/[FAIL]/[SKIP]，失败项下面缩进给排查建议；
    有任何 FAIL 时退出码为 1，可以直接当 CI 的门禁。

判断逻辑全在 sysdoctor_core.llm_probe，本文件只做参数解析与打印，
好处是探测逻辑可以被单元测试覆盖，不需要起内核也不需要网络。
"""

import argparse
import os
import sys

# argparse：标准库命令行解析器，自动带 --help 与参数错误提示。
# os：读环境变量，让 CI 不传参数也能跑。
# sys：改模块搜索路径，并决定退出码。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 允许从仓库根目录直接运行本文件：把 sysdoctor/ 放进模块搜索路径。
# 详见 eval/check_requirements.py 里同样的写法。

from sysdoctor_core.llm_probe import (  # noqa: E402
    FAIL,
    SKIP,
    ProbeResult,
    compare_latency,
    exit_code,
    first_latency,
    probe_kernel,
    probe_llm_layer,
    probe_openai_endpoint,
)


def _print(results: list[ProbeResult]) -> None:
    """打印结果；FAIL 的那条把 hint 缩进一行接在后面。

    results : 要打印的结果列表
    """
    for item in results:
        print(item.line())
        if item.status == FAIL and item.hint:
            # 缩进两个空格，表示"这是上一条的补充说明"，
            # 而不是一条独立的检查项。
            print(f"       ↳ {item.hint}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="LLM 链路体检：端点 → 内核 → 项目 LLM 层",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("LLM_BASE_URL", ""),
        help="OpenAI 兼容端点根地址，必须含 /v1（默认读 LLM_BASE_URL）",
    )
    parser.add_argument(
        "--api-key",
        default=os.getenv("LLM_API_KEY", ""),
        help="端点密钥（默认读 LLM_API_KEY；本地 vLLM 可留空）",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("LLM_MODEL", ""),
        help="模型名，如 qwen3.5-9b（默认读 LLM_MODEL）",
    )
    parser.add_argument(
        "--kernel-url",
        default=os.getenv("CEREBRUM_KERNEL_URL", ""),
        help="AIOS 内核根地址（默认读 CEREBRUM_KERNEL_URL；不传则跳过内核相关的两层）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="端点与内核的单次超时秒数，默认 15；应用层固定用业务默认的 120",
    )
    args = parser.parse_args()
    # parse_args 同时处理 --help 和参数错误；
    # 它返回的是一个命名空间对象，用 args.xxx 取值。

    results: list[ProbeResult] = []

    # ── 第 1 层：端点 ──
    if args.base_url:
        results += probe_openai_endpoint(
            args.base_url,
            args.api_key,
            args.model,
            timeout=args.timeout,
        )
    else:
        results.append(
            ProbeResult("端点检查", SKIP, "未提供 --base-url / LLM_BASE_URL")
        )

    # ── 第 2、3 层：内核与应用层 ──
    if not args.kernel_url:
        results.append(ProbeResult("内核检查", SKIP, "未提供 --kernel-url"))
        results.append(ProbeResult("应用层检查", SKIP, "未提供 --kernel-url"))
    else:
        kernel_results = probe_kernel(args.kernel_url, timeout=args.timeout)
        results += kernel_results

        if any(item.status == FAIL for item in kernel_results):
            # 内核都没通，再打 /query 只会得到同一个连接错误，
            # 多一条 FAIL 反而稀释了真正的根因。
            results.append(
                ProbeResult("项目 LLM 层（/query）", SKIP, "内核不可用，跳过")
            )
        else:
            # 关键顺序：sysdoctor_core.llm 在 import 时就把 CEREBRUM_KERNEL_URL
            # 读进模块级常量 KERNEL，之后再改环境变量不生效。
            # 所以必须先写环境变量，再 import——这也是这里用函数内 import 的原因。
            os.environ["CEREBRUM_KERNEL_URL"] = args.kernel_url

            from sysdoctor_core.llm import chat_text  # 延迟导入，理由见上

            results.append(probe_llm_layer(chat_text))

    _print(results)

    # 两侧数据都拿到时才打对比行；这是 HANDOFF 里
    # "直连 vLLM vs 经 AIOS" 那条待办的量化入口。
    if args.base_url and args.kernel_url:
        print(
            compare_latency(
                first_latency(results, "端点对话调用"),
                first_latency(results, "项目 LLM 层（/query）"),
            )
        )

    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
    # raise SystemExit(码) 是脚本设置退出码的标准写法；
    # 也可以写 sys.exit(码)，两者等价，这里与仓库其它 eval 脚本保持一致。
