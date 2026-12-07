"""压测器与 mock 服务的端到端测试。

这些测试会真的起一个本地 HTTP 服务、真的发请求，
但服务是 mock，不依赖 GPU、不依赖外网，通常几百毫秒内跑完。

覆盖的三条主路径：
    1. 流式成功：TTFT 可测、usage 可读、Goodput 正确；
    2. 全部失败：成功率 0、错误样例非空；
    3. 非流式：TTFT 退化为总耗时。
"""

import pytest

from hive.bench.loadgen import LoadConfig, report_to_markdown, run_load
from hive.bench.mock_server import MockConfig, create_server


def _base_url(server) -> str:
    """从 server 取出实际监听地址，拼成 OpenAI 兼容根路径。"""
    host, port = server.server_address[:2]
    return f"http://{host}:{port}/v1"


@pytest.fixture()
def mock_server():
    """起一个 8 token、1ms 间隔的 mock 服务，测试结束自动关闭。

    yield 之前是 setup，yield 之后是 teardown；即使测试失败也会执行。
    """
    server, _ = create_server(port=0, config=MockConfig(tokens=8, delay_ms=1.0))
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_streaming_load_reports_metrics(mock_server):
    """流式压测：成功、TTFT/TPOT 有值、Goodput 按 SLO 计算。"""
    cfg = LoadConfig(
        base_url=_base_url(mock_server),
        model="mock-model",
        concurrency=2,
        requests=6,
        max_tokens=8,
        prompt_chars=40,
        slo_ttft_ms=2000,
    )

    report = run_load(cfg)
    summary = report.summary

    assert summary["ok"] == 6
    assert summary["failed"] == 0
    assert summary["success_rate"] == 1.0
    assert summary["goodput"] == 6
    assert summary["ttft_ms"]["p95"] > 0
    assert summary["tpot_ms"]["mean"] > 0
    assert summary["token_source"] == "usage"
    assert summary["completion_tokens"] == 48  # 6 × 8
    assert report.wall_s > 0


def test_all_failures_are_counted(mock_server):
    """服务端全 500 时：成功率 0，错误样例能定位问题。"""
    server, _ = create_server(port=0, config=MockConfig(tokens=4, delay_ms=0.0, fail_rate=1.0))
    try:
        cfg = LoadConfig(
            base_url=_base_url(server),
            model="mock-model",
            concurrency=2,
            requests=4,
            max_tokens=4,
            prompt_chars=20,
        )

        report = run_load(cfg)

        assert report.summary["ok"] == 0
        assert report.summary["failed"] == 4
        assert report.summary["success_rate"] == 0.0
        assert report.summary["goodput"] == 0
        assert report.errors
        assert "HTTP 500" in report.errors[0]
    finally:
        server.shutdown()
        server.server_close()


def test_non_streaming_ttft_equals_total(mock_server):
    """非流式下无法拆分首 token，TTFT 应等于总耗时（报告里会标注口径）。"""
    cfg = LoadConfig(
        base_url=_base_url(mock_server),
        model="mock-model",
        concurrency=1,
        requests=2,
        max_tokens=8,
        prompt_chars=20,
        stream=False,
    )

    report = run_load(cfg)

    assert report.summary["ok"] == 2
    # 单个请求的 TTFT 和 total 相等；P95 也应当一致（只有两个样本）。
    assert report.summary["ttft_ms"]["p95"] == report.summary["total_ms"]["p95"]


def test_markdown_contains_key_sections(mock_server):
    """Markdown 报告必须包含配置表和口径说明，方便直接贴进交接文档。"""
    cfg = LoadConfig(
        base_url=_base_url(mock_server),
        model="mock-model",
        concurrency=1,
        requests=1,
        max_tokens=4,
        prompt_chars=20,
    )
    report = run_load(cfg)
    text = report_to_markdown(report)

    assert "# M0 压测报告" in text
    assert "Goodput" in text
    assert "token_source" in text


def test_invalid_config_rejected_before_network():
    """参数不合法时在发请求前就报错，不能白白打一轮网络。"""
    cfg = LoadConfig(model="", requests=0)

    with pytest.raises(ValueError):
        run_load(cfg)
