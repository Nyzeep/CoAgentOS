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
