"""智能体基类：固定「收信 → 处理 → 写黑板 → 回信」流水线与证据白名单护栏。"""

import contextvars
import json
import os
import threading
import time
from typing import Any, ClassVar

from sysdoctor_core.bus import Bus, Msg
from sysdoctor_core.llm import chat_json
from sysdoctor_core.schemas import (
    MAX_ANALYSIS_ITEMS,
    Answer,
    Cap,
    Finding,
    Findings,
    SeverityReport,
)
from tools.sysprobe import client

_STOP_KIND = "__stop__"
_ANALYST_ARGS = ("target", "since")


class BaseAgent:
    """独立收信线程基类；子类仅需实现 handle()。"""

    def __init__(self, name: str, bus: Bus | None = None, *, timeout: float = 120.0, chat_fn=None) -> None:
        # 参数顺序 name 在前以兼容 Cerebrum AgentRunner(agent_class(agent_name))
        self.name = name
        self.bus = bus if bus is not None else Bus(os.devnull)
        self.timeout = timeout
        self.chat_fn = chat_fn
        # 必须在 __init__ 注册收件箱，避免 start() 前到达的消息落入临时队列
        self.bus.register(name)
        self._thread: threading.Thread | None = None

    def _call_chat_json(self, *args, **kwargs):
        fn = self.chat_fn if self.chat_fn is not None else chat_json
        return fn(*args, **kwargs)

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        # copy_context 让 caller 线程绑定的 LLM 遥测 ContextVar 透传至 agent 工作线程
        ctx = contextvars.copy_context()
        thread = threading.Thread(target=ctx.run, args=(self.serve,), name=self.name, daemon=True)
        self._thread = thread
        thread.start()
        self.bus.log("agent_start", name=self.name)
        return thread

    def stop(self, wait: float = 2.0) -> None:
        self.bus.send(Msg(self.name, self.name, _STOP_KIND, {}))
        if self._thread is not None:
            self._thread.join(timeout=wait)

    def serve(self) -> None:
        while True:
            msg = self.bus.recv(self.name)
            if msg.kind == _STOP_KIND:
                break
            self._run_task(msg)
        self.bus.log("agent_stop", name=self.name)

    def _run_task(self, msg: Msg) -> None:
        self.bus.log("task_start", id=msg.id, frm=msg.sender, kind=msg.kind)
        task_id = msg.body.get("task_id") if isinstance(msg.body, dict) else None

        try:
            result = self.handle(msg)
        except Exception as exc:
            # 异常统一收敛为 failed 响应，防止收信线程退出导致上游永久超时
            result = {"status": "failed", "need": f"处理失败：{exc}"[:300]}
            self.bus.log("task_error", id=msg.id, kind=msg.kind, err=str(exc)[:300])

        if not isinstance(result, dict):
            result = {
                "status": "failed",
                "need": f"handle() 必须返回 dict，实际是 {type(result).__name__}",
            }

        if task_id:
            # 固定顺序：先写黑板再回信，回信只携带 task_id 与状态
            self.bus.put_result(task_id, result)
            self.bus.log("board_put", task_id=task_id)
            reply_body = {"task_id": task_id, "status": result.get("status", "ok")}
        else:
            reply_body = result

        self.bus.reply(msg, reply_body)
        self.bus.log("task_end", id=msg.id, status=reply_body.get("status", "ok"))

    def handle(self, msg: Msg) -> dict:
        raise NotImplementedError(f"{type(self).__name__} 必须实现 handle()")

    def run(self, task_input: str) -> dict:
        """Cerebrum 单智能体调试入口。"""
        return self.handle(Msg("user", self.name, "task", {"task_input": task_input}))


class AnalystAgent(BaseAgent):
    """领域分析员基类：采集 → 模型严重度定级 → 确定性证据校验与字段回填。"""

    SUB: ClassVar[str]
    CAP: ClassVar[Cap]
    SYSTEM: ClassVar[str]
    ARGS: ClassVar[tuple[str, ...]] = _ANALYST_ARGS

    def __init__(self, name: str, bus=None, **kwargs) -> None:
        super().__init__(name, bus, **kwargs)
        # 单任务内缓存探针结果供追问复用，避免重复采样（只缓存成功结果）
        self._probe_cache: dict[tuple, dict] = {}

    def handle(self, msg: Msg) -> dict:
        if msg.kind not in {"task", "ask"}:
            return {
                "status": "failed",
                "findings": [],
                "need": f"不支持的消息类型：{msg.kind}（当前只处理 task/ask）",
            }

        data = self.collect(msg)
        if not client.check(data):
            return {
                "status": "failed",
                "findings": [],
                "need": data.get("error", "探针采集失败"),
            }

        allowed = self._collect_ids(data)

        if msg.kind == "ask":
            answer, dropped = self.answer(msg.body, data, allowed)
            if dropped:
                self.bus.log("evidence_dropped", name=self.name, evidence_dropped=dropped)
            return answer.model_dump()

        _, omitted_ids = self._bounded_anomaly_ids(data)
        found = self.analyze(msg.body, data)
        analysis_allowed = self._analysis_ids(data, allowed)
        clean, stats = self.validate_evidence(found, analysis_allowed, data)

        if stats["findings_dropped"] or stats["evidence_dropped"]:
            self.bus.log("evidence_dropped", name=self.name, **stats)

        out = clean.model_dump()
        if omitted_ids:
            out["omitted_anomalies"] = omitted_ids
        out["evidence_map"] = self._entity_map(data)
        return out

    def collect(self, msg: Msg) -> dict:
        # 过滤空字符串参数，避免触发 client SAFE_ARG 最小长度校验
        kwargs = {key: msg.body[key] for key in self.ARGS if msg.body.get(key)}
        key = (self.SUB, tuple(sorted(kwargs.items())))
        if msg.kind == "task":
            self._probe_cache.clear()
        if msg.kind == "ask" and key in self._probe_cache:
            self.bus.log("probe_cache_hit", name=self.name, sub=self.SUB)
            return self._probe_cache[key]

        started = time.perf_counter()
        data = client.probe(self.SUB, **kwargs)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        ok = client.check(data)
        is_replay = bool(
            client.current_replay() if hasattr(client, "current_replay") else client.REPLAY
        )
        self.bus.log(
            "probe_done",
            name=self.name,
            sub=self.SUB,
            ok=ok,
            latency_ms=latency_ms,
            items=len(data.get("items") or []) if isinstance(data, dict) else 0,
            anomalies=len(data.get("anomalies") or []) if isinstance(data, dict) else 0,
            replay=is_replay,
            error="" if ok else str(data.get("error", ""))[:160],
        )

        if ok:
            if len(self._probe_cache) >= 8:
                self._probe_cache.clear()
            self._probe_cache[key] = data
        else:
            # 失败不得命中旧缓存
            self._probe_cache.pop(key, None)
        return data

    def analyze(self, task: dict, data: dict) -> Findings:
        """模型仅对 anomalies 输出 severity；title/detail/evidence 由确定性代码组装。"""
        anomaly_ids, omitted_ids = self._bounded_anomaly_ids(data)
        if not anomaly_ids:
            return Findings(status="ok", findings=[])

        expected = len(anomaly_ids)
        anomaly_set = set(anomaly_ids)
        focused = dict(data)
        focused["anomalies"] = anomaly_ids
        # 剔除非异常项与 entities 字段以压缩 prefill token；evidence_map 仍从完整 data 提取
        focused_items = [
            {k: v for k, v in item.items() if k != "entities"}
            for item in (data.get("items") or [])
            if isinstance(item, dict) and item.get("id") in anomaly_set
        ]
        focused["items"] = focused_items
        hidden = len(data.get("items") or []) - len(focused_items)

        user = self._render(task, focused) + (
            f"\n【输入视图】已省略 {hidden} 条非异常 items；你只需给列出的 anomalies 定级。"
            f"\n【输出数量】anomalies 共 {expected} 条，severities 必须恰好 {expected} 项，顺序一一对应。"
        )
        if omitted_ids:
            user += f"\n【截断说明】另有 {len(omitted_ids)} 条 anomalies 未送入本次定级；不要为它们输出 severity。"

        def check_count(report: SeverityReport) -> str | None:
            return (
                None
                if len(report.severities) == expected
                else f"severities 长度 {len(report.severities)} 必须等于 anomalies 数量 {expected}"
            )

        report = self._call_chat_json(
            self.name,
            self.SYSTEM,
            user,
            SeverityReport,
            temperature=0.0,
            max_tokens=80,
            retries=1,
            check=check_count,
        )
        findings = [
            Finding(title="", severity=severity, evidence=[eid], detail="")
            for eid, severity in zip(anomaly_ids, report.severities)
        ]
        return Findings(status="ok", findings=findings)

    def answer(self, body: dict, data: dict, allowed: set[str]) -> tuple[Answer, int]:
        user = self._render(body, data)
        found = self._call_chat_json(
            self.name,
            self.SYSTEM,
            user + "\n\n这是一次追问。请输出 Answer JSON：answer 用一两句话回答 question；evidence 只列本次探针输出中真实出现的 id，没有就留空。",
            Answer,
            temperature=0.0,
            max_tokens=300,
        )
        good = [eid for eid in found.evidence if eid in allowed]
        return found.model_copy(update={"evidence": good}), len(found.evidence) - len(good)

    def validate_evidence(self, found: Findings, allowed: set[str], data: dict | None = None) -> tuple[Findings, dict]:
        """剔除不在 allowed 白名单中的证据与重复项；零发现时保持 status='ok'。"""
        kept: list[Finding] = []
        stats = {"findings_dropped": 0, "evidence_dropped": 0, "duplicates_dropped": 0}
        used_evidence: set[str] = set()
        index = self._items_by_id(data or {})

        for item in found.findings:
            good = [eid for eid in item.evidence if eid in allowed]
            stats["evidence_dropped"] += len(item.evidence) - len(good)
            if not good:
                stats["findings_dropped"] += 1
                continue
            if used_evidence & set(good):
                stats["duplicates_dropped"] += 1
                continue
            used_evidence.update(good)

            detail = self._detail_for(good, data or {}, _index=index)
            title = self._title_for(good, data or {}, _index=index) or item.title
            kept.append(item.model_copy(update={"evidence": good, "detail": detail, "title": title}))

        clean = found.model_copy(update={"findings": kept})
        # status 表示分析链路是否成功，不代表主机是否健康
        normalized_need = clean.need if clean.status == "need_info" else ""
        clean = clean.model_copy(update={"status": "ok", "need": normalized_need})
        return clean, stats

    @staticmethod
    def _items_by_id(data: dict) -> dict[str, dict]:
        return {
            item["id"]: item
            for item in (data.get("items") or [])
            if isinstance(item, dict) and item.get("id")
        }

    @staticmethod
    def _title_for(evidence: list[str], data: dict, *, _index: dict[str, dict] | None = None) -> str:
        items = _index if _index is not None else AnalystAgent._items_by_id(data)
        first = items.get(evidence[0], {}) if evidence else {}
        if "mount" in first:
            metric = "inode" if float(first.get("inode_pct") or 0) > float(first.get("use_pct") or 0) else "空间"
            return f"{first['mount']} {metric}使用率异常"
        if "pid" in first:
            return f"{first.get('comm', '未知进程')} 进程资源异常"
        if "load1" in first:
            return "系统负载异常"
        if "use_pct" in first and "total_gb" in first:
            return "内存使用率异常"
        if "close_wait" in first or "time_wait" in first:
            return "TCP 连接状态异常"
        if "listening" in first:
            return f"{first.get('comm', '未知进程')} 端口连接异常"
        if "count" in first and "unit" in first:
            return f"{first['unit']} 错误日志高频"
        return ""

    @staticmethod
    def _detail_for(evidence: list[str], data: dict, *, _index: dict[str, dict] | None = None) -> str:
        items = _index if _index is not None else AnalystAgent._items_by_id(data)
        chunks = []
        for eid in evidence:
            item = items.get(eid) or {}
            facts = [
                f"{key}={value}"
                for key, value in item.items()
                if key not in {"id", "entities", "sample", "template"}
                and isinstance(value, (str, int, float, bool))
            ][:8]
            if facts:
                chunks.append(f"{eid}: " + "; ".join(facts))
        return "；".join(chunks)

    @staticmethod
    def _entity_map(data: dict) -> dict[str, list[str]]:
        return {
            item["id"]: list(item.get("entities") or [])
            for item in (data.get("items") or [])
            if isinstance(item, dict) and item.get("id")
        }

    @staticmethod
    def _bounded_anomaly_ids(data: dict) -> tuple[list[str], list[str]]:
        all_ids = list(data.get("anomalies") or [])
        return all_ids[:MAX_ANALYSIS_ITEMS], all_ids[MAX_ANALYSIS_ITEMS:]

    @staticmethod
    def _analysis_ids(data: dict, allowed: set[str]) -> set[str]:
        if "anomalies" not in data:
            return allowed
        return allowed & set(data.get("anomalies") or [])

    @staticmethod
    def _collect_ids(node: Any) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "id" and isinstance(value, str):
                    found.add(value)
                else:
                    found |= AnalystAgent._collect_ids(value)
        elif isinstance(node, list):
            for item in node:
                found |= AnalystAgent._collect_ids(item)
        return found

    @staticmethod
    def _render(task: dict, data: dict, max_chars: int = 6000) -> str:
        items = data.get("items")
        note = ""
        trimmed = data

        if isinstance(items, list):
            kept: list[dict] = []
            used = 0
            for item in items:
                size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
                if used + size > max_chars:
                    break
                kept.append(item)
                used += size
            if len(kept) < len(items):
                trimmed = dict(data)
                trimmed["items"] = kept
                note = f"\n（证据共 {len(items)} 条，为节省上下文只列出前 {len(kept)} 条）"

        # 紧凑 JSON 序列化可减少约 12~18% 的 prefill 字符数
        evidence_text = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
        task_text = json.dumps(task, ensure_ascii=False, separators=(",", ":"))
        return (
            f"任务：{task_text}\n\n"
            f"探针输出：\n{evidence_text}{note}\n\n"
            "请只输出 JSON，不要解释；只能使用输入中的事实，不得编造。"
        )
