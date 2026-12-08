"""
trace_eval 的离线自检。

这里不启动任何智能体，只用人工构造的事件流验证评分算法：
    并发峰值怎么算、双向交互怎么配对、依赖违例怎么发现、串并对比怎么算。

为什么要人工构造而不是跑真流程：
    真流程测试的是系统集成；这里测试的是评分口径。
    两件事混在一起时，失败了你不知道是系统错了还是评分器错了。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sysdoctor_core.trace_eval import (  # noqa: E402
    analyze_trace,
    check_requirements,
    compare_durations,
    dependency_violations,
    interaction_pairs,
    peak_parallel,
    task_intervals,
)


def _ev(ts, ev, **kw):
    """造一条 trace 事件。字典解包 **kw 把调用处多写的字段原样并进去。"""
    return {"ts": ts, "ev": ev, **kw}


def _good_trace():
    """构造一份理论上应该全 PASS 的 trace。

    时间单位是秒，和 Bus.log 写入的 time.time() 一致；
    这里从 0 开始只是为了好算，绝对值不影响算法。
    """
    events = [
        _ev(0.0, "run_start"),
        *[
            _ev(0.01 + i * 0.01, "assign", task=task, capability=cap, agent=agent)
            for i, (task, cap, agent) in enumerate(
                [
                    ("t_resource", "cpu_mem", "resource_analyst"),
                    ("t_disk", "disk", "storage_analyst"),
                    ("t_network", "network", "network_analyst"),
                    ("t_log", "log", "log_analyst"),
                ]
            )
        ],
    ]

    # 4 个 Analyst 的窗口故意重叠：0.10~1.00 这一段四路同时在跑。
    for i, (task, agent, start, end) in enumerate(
        [
            ("t_resource", "resource_analyst", 0.10, 1.00),
            ("t_disk", "storage_analyst", 0.20, 1.10),
            ("t_network", "network_analyst", 0.30, 1.20),
            ("t_log", "log_analyst", 0.40, 1.30),
        ],
        1,
    ):
        # 请求与响应使用连续 id。interaction_pairs 只靠 reply_to 对账，
        # 不关心业务正文，所以 body 在这里可以省略。
        events.extend(
            [
                _ev(start - 0.01, "msg", id=i, frm="planner", to=agent, kind="task", reply_to=None),
                _ev(start, "task_start", task=task, deps=[]),
                _ev(end, "task_end", task=task, state="done"),
                _ev(end + 0.01, "msg", id=100 + i, frm=agent, to="planner", kind="task_reply", reply_to=i),
            ]
        )

    events.extend(
        [
            _ev(1.40, "task_start", task="t_diagnose", deps=["t_resource", "t_disk", "t_network", "t_log"]),
            _ev(1.90, "task_end", task="t_diagnose", state="done"),
            _ev(2.00, "run_end"),
        ]
    )
    return events


def test_peak_parallel_detects_four_way_overlap():
    """峰值并发应该从时间区间重叠算出来，而不是简单数任务个数。"""
    intervals = task_intervals(_good_trace())
    assert len(intervals) == 5
    assert peak_parallel(intervals) == 4


def test_interaction_pairs_require_real_replies():
    """只有请求没有回复不算双向交互；有 reply_to 配对才算。"""
    pairs = interaction_pairs(_good_trace())
    assert len(pairs) == 4
    assert ("planner", "storage_analyst") in pairs


def test_interaction_pairs_exclude_user_by_default():
    """user ↔ planner 不是智能体之间的交互，默认不能算进 3 对要求。"""
    events = [
        _ev(0.0, "msg", id=1, frm="user", to="planner", kind="job", reply_to=None),
        _ev(0.1, "msg", id=2, frm="planner", to="user", kind="job_reply", reply_to=1),
    ]

    assert interaction_pairs(events) == []
    assert interaction_pairs(events, include_user=True) == [("planner", "user")]


def test_requirements_pass_on_good_trace():
    """完整事件流应满足 4 类 agent、4 并发、3 对交互、依赖和自动分配要求。"""
    results = check_requirements(_good_trace())
    assert all(item.passed for item in results)


def test_dependency_violation_is_reported():
    """下游早于上游结束启动时必须被抓到。"""
    events = [
        _ev(0.0, "task_start", task="a", deps=[]),
        _ev(0.1, "task_start", task="b", deps=["a"]),
        _ev(0.5, "task_end", task="a", state="done"),
        _ev(0.6, "task_end", task="b", state="done"),
    ]
    assert dependency_violations(events)


def test_compare_durations_scores_twenty_percent_reduction():
    """串行 4 秒、并行 2 秒 => 时间减少 50%，加速比 2x。"""
    serial = [_ev(0.0, "run_start"), _ev(4.0, "run_end")]
    parallel = [_ev(0.0, "run_start"), _ev(2.0, "run_end")]
    result = compare_durations(serial, parallel)
    assert result["speedup"] == 2.0
    assert result["time_reduction"] == 0.5
    assert result["meets_20pct"]


def test_analyze_trace_uses_only_last_run():
    """同一个文件追加多轮实验时，只统计最后一轮，避免历史峰值污染本轮。"""
    old = [
        _ev(0.0, "run_start"),
        _ev(0.1, "task_start", task="old", deps=[]),
        _ev(9.0, "task_end", task="old", state="done"),
        _ev(9.1, "run_end"),
    ]
    new = [
        _ev(10.0, "run_start"),
        _ev(10.1, "task_start", task="new", deps=[]),
        _ev(11.1, "task_end", task="new", state="done"),
        _ev(11.2, "run_end"),
    ]
    summary = analyze_trace(old + new)
    assert [item["task"] for item in summary["tasks"]] == ["new"]
    # time.time() 是浮点数，0.1 不能精确二进制表示；
    # pytest.approx 允许极小误差，正是为这种浮点比较准备的。
    assert summary["duration_ms"] == pytest.approx(1200.0)
