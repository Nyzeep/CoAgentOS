#!/usr/bin/env python3
"""审计一次 SysDoctor 黑板结果是否“正确且有证据”。"""

import argparse
import json
import sys
from pathlib import Path

TASKS = ("t_resource", "t_disk", "t_network", "t_log")


def audit(board: dict, required: set[str]) -> list[tuple[bool, str]]:
    """返回 (是否通过, 人类可读说明) 列表；规则全部确定性，不用模型裁判。"""
    checks = []
    job_ok = (board.get("job") or {}).get("status") == "ok"
    checks.append((job_ok, "端到端 job 状态为 ok"))

    refs = {
        f"{tid}#{index}"
        for tid in TASKS
        for index, _ in enumerate(((board.get(tid) or {}).get("findings") or []))
    }
    causes = ((board.get("t_diag") or {}).get("root_causes") or [])
    cause_refs = {ref for cause in causes for ref in cause.get("findings") or []}
    checks.append((bool(causes), "至少形成 1 个根因"))
    checks.append((bool(cause_refs), "根因至少引用 1 条上游 finding"))
    checks.append((cause_refs <= refs, "所有根因引用都指向真实存在的上游 finding"))

    # required 里带 # 的按“任务#序号”检查；不带 # 的按证据 id 检查。
    # 后者更稳健：模型漏掉一条无关 finding 时序号会前移，但 proc:4242 这类事实不变。
    finding_evidence = {
        f"{tid}#{index}": set(item.get("evidence") or [])
        for tid in TASKS
        for index, item in enumerate(((board.get(tid) or {}).get("findings") or []))
    }
    covered_evidence = set().union(*(finding_evidence.get(ref, set()) for ref in cause_refs)) if cause_refs else set()
    required_refs = {item for item in required if "#" in item}
    required_evidence = required - required_refs
    checks.append((required_refs <= cause_refs, f"覆盖指定 finding 引用 {sorted(required_refs)}"))
    checks.append((required_evidence <= covered_evidence, f"覆盖场景关键证据 {sorted(required_evidence)}"))

    evidence_map = {
        eid
        for tid in TASKS
        for eid in (((board.get(tid) or {}).get("evidence_map") or {}).keys())
    }
    used_evidence = {
        eid
        for tid in TASKS
        for item in ((board.get(tid) or {}).get("findings") or [])
        for eid in item.get("evidence") or []
    }
    checks.append((used_evidence <= evidence_map, "所有 finding 证据 id 均来自探针 evidence_map"))

    actions = ((board.get("t_diag") or {}).get("actions") or [])
    cause_ids = {cause.get("id") for cause in causes}
    checks.append((all(action.get("for") in cause_ids for action in actions), "所有建议命令都回指有效根因"))
    checks.append((all(action.get("risk") != "deny" for action in actions), "deny 命令未进入最终建议"))
    return checks


def audit_health(board: dict) -> list[tuple[bool, str]]:
    """审计健康负对照：链路应成功，但不能编造根因/命令/领域异常。"""
    findings = {
        tid: ((board.get(tid) or {}).get("findings") or [])
        for tid in TASKS
    }
    diagnosis = board.get("t_diag") or {}
    return [
        ((board.get("job") or {}).get("status") == "ok", "健康巡检 job 状态为 ok"),
        (not (diagnosis.get("root_causes") or []), "健康巡检没有编造根因"),
        (not (diagnosis.get("actions") or []), "健康巡检没有编造建议命令"),
        (all(not items for items in findings.values()), "四个领域均未发现异常"),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="SysDoctor 正确性证据审计")
    parser.add_argument("board", help="orchestrator 生成的 *.board.json")
    parser.add_argument("--expect", action="append", default=[], help="必须覆盖的证据 id 或 finding 引用，可重复传入")
    parser.add_argument("--expect-health", action="store_true", help="按健康负对照审计：成功但不能有根因/异常")
    args = parser.parse_args()

    board = json.loads(Path(args.board).read_text(encoding="utf-8"))
    checks = audit_health(board) if args.expect_health else audit(board, set(args.expect))
    for ok, text in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {text}")
    return 0 if all(ok for ok, _ in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
