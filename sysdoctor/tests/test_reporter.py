"""Reporter 确定性渲染的回归测试。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.reporter.entry import ReporterAgent  # noqa: E402


def test_summary_includes_every_root_cause_in_order():
    """结论摘要是用户最先看到的一行，多根因不能只保留第一条。"""
    diagnosis = {
        "root_causes": [
            {"summary": "demo-svc复合异常导致服务变慢/502"},
            {"summary": "/data磁盘压力导致服务变慢/502"},
            {"summary": "/data磁盘压力导致服务变慢/502"},
        ]
    }

    assert ReporterAgent.summary(diagnosis) == "demo-svc复合异常导致服务变慢/502；/data磁盘压力导致服务变慢/502"


def test_healthy_empty_diagnosis_is_rendered_as_health_not_missing_evidence():
    """健康负对照应明确写“未发现异常”，不能像证据不足的失败报告。"""
    diagnosis = {"root_causes": [], "actions": [], "healthy": True}

    assert ReporterAgent.summary(diagnosis) == "未发现需要处理的异常。"
    markdown = ReporterAgent("reporter").render("巡检", {}, diagnosis, {})
    assert "四个领域均未发现需要处理的异常" in markdown
    assert "- 无。" in markdown
    assert "需要人工继续收集证据" not in markdown
