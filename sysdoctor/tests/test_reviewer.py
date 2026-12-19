"""Reviewer 审查逻辑的离线自检。

重点锁住两条承诺：
    1. 多条建议命令的 guard 检查互相独立，用线程池并行而不是逐条串行等子进程；
    2. 并行后 kept / issues 顺序仍与原始 actions 一致，安全结论口径不变。
"""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.reviewer.entry import ReviewerAgent  # noqa: E402


def test_sanitize_actions_runs_guards_in_parallel_and_keeps_order(monkeypatch):
    """4 条命令同时检查时应有重叠；deny 被删除，confirm/error/safe 顺序不变。"""
    active = 0
    peak = 0
    lock = threading.Lock()

    def fake_guard(cmd: str) -> dict:
        """假 guard：统计同时在跑的检查数，再按命令名返回固定风险等级。"""
        nonlocal active, peak
        with lock:
            # with lock 保证多个 worker 线程不会同时改写 active/peak；
            # 不加锁时计数可能丢更新，测出来的并发数会不稳定。
            active += 1
            peak = max(peak, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        if cmd == "rm -rf /":
            return {"level": "deny", "reason": "destructive"}
        if cmd == "systemctl restart demo":
            return {"level": "confirm"}
        if cmd == "missing-guard":
            return {"error": "guard 不可用"}
        return {"level": "safe"}

    monkeypatch.setattr("agents.reviewer.entry.client.guard", fake_guard)

    diagnosis = {
        "actions": [
            {"cmd": "df -h /tmp", "purpose": "确认磁盘", "for": "rc1"},
            {"cmd": "rm -rf /", "purpose": "危险命令", "for": "rc1"},
            {"cmd": "systemctl restart demo", "purpose": "需要确认", "for": "rc1"},
            {"cmd": "missing-guard", "purpose": "无法验证", "for": "rc1"},
            {"cmd": "journalctl -u demo -n 100 --no-pager", "purpose": "看日志", "for": "rc1"},
        ]
    }

    cleaned, issues = ReviewerAgent("reviewer").sanitize_actions(diagnosis)

    # 5 条命令至少应出现 2 个并发 guard；串行实现 peak 恒为 1。
    assert peak >= 2
    assert [item["cmd"] for item in cleaned["actions"]] == [
        "df -h /tmp",
        "systemctl restart demo",
        "missing-guard",
        "journalctl -u demo -n 100 --no-pager",
    ]
    assert [item["risk"] for item in cleaned["actions"]] == [
        "safe",
        "confirm",
        "unverified",
        "safe",
    ]
    # issues 的顺序必须跟随原始 actions：deny 在索引 1，其余风险紧跟其后。
    assert [item["target"] for item in issues] == [
        "actions[1]",
        "actions[2]",
        "actions[3]",
    ]


def test_sanitize_actions_handles_empty_actions_without_starting_pool():
    """没有建议命令时直接返回，不创建线程池。"""
    diagnosis = {"actions": []}

    cleaned, issues = ReviewerAgent("reviewer").sanitize_actions(diagnosis)

    assert cleaned["actions"] == []
    assert issues == []
