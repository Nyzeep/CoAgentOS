"""M0 报告分析器的离线测试。

用两份手工构造的报告覆盖"旧格式缺字段"和"新格式带 E2E/metrics"，
确保分析器不会因为某个字段缺失而中断。
"""

import json

from hive.bench.analyze import analyze_reports, load_report, main, render_markdown


def _old_report() -> dict:
    """旧版 loadgen 报告：没有 goodput_all / metrics。"""
    return {
        "config": {"concurrency": 4, "requests": 100},
        "wall_s": 10.0,
        "summary": {
            "requests": 100,
            "success_rate": 1.0,
            "ttft_ms": {"p50": 100.0, "p95": 238.0},
            "tpot_ms": {"mean": 33.3},
            "total_ms": {"p50": 4000.0, "p95": 4470.0, "p99": 5000.0},
            "output_tokens_per_s": 115.6,
            "requests_per_s": 0.9,
            "goodput": 100,
        },
        "errors": [],
    }


def _new_report() -> dict:
    """新版报告：带 E2E SLO、goodput_all、前缀缓存命中率。"""
    report = _old_report()
    report["config"] = {"concurrency": 16, "requests": 100}
    report["summary"].update(
        {
            "slo_e2e_ms": 15000.0,
            "goodput_all": 72,
            "ttft_ms": {"p50": 120.0, "p95": 1029.2},
            "tpot_ms": {"mean": 84.6},
            "total_ms": {"p50": 11000.0, "p95": 11773.0, "p99": 12000.0},
            "output_tokens_per_s": 174.7,
            "requests_per_s": 1.36,
        }
    )
    report["metrics"] = {"prefix_cache_hit_rate": 0.87, "samples": 10}
    return report


def test_analyze_reports_handles_old_and_new(tmp_path):
    """旧报告不炸，新报告能读出 E2E 与命中率。"""
    old_path = tmp_path / "c4.json"
    new_path = tmp_path / "c16.json"
    old_path.write_text(json.dumps(_old_report()), encoding="utf-8")
    new_path.write_text(json.dumps(_new_report()), encoding="utf-8")

    rows = analyze_reports([load_report(str(old_path)), load_report(str(new_path))])

    assert len(rows) == 2
    assert rows[0]["goodput_all"] is None
    assert rows[0]["prefix_cache_hit_rate"] is None
    assert rows[1]["goodput_all"] == 72
    assert rows[1]["e2e_slo"] == 15000.0
    assert rows[1]["prefix_cache_hit_rate"] == 0.87


def test_render_markdown_contains_header_and_missing_placeholder():
    """表格要有表头；缺失值显示为 '-'，而不是 None。"""
    rows = analyze_reports([_old_report()])

    text = render_markdown(rows)

    assert "| 并发 |" in text
    assert "Goodput (E2E)" in text
    assert "| - |" in text or "| - " in text


def test_main_reads_glob_and_writes_output(tmp_path, capsys):
    """命令行入口能展开 glob、打印并落盘。"""
    for concurrency in (1, 2):
        path = tmp_path / f"c{concurrency}.json"
        report = _old_report()
        report["config"]["concurrency"] = concurrency
        path.write_text(json.dumps(report), encoding="utf-8")

    out = tmp_path / "summary.md"
    code = main([str(tmp_path / "c*.json"), "--output", str(out)])
    captured = capsys.readouterr()

    assert code == 0
    assert "| 并发 |" in captured.out
    assert out.read_text(encoding="utf-8").startswith("| 并发 |")
