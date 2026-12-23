/* CoAgentOS Studio v2 — Serene Codex Cloud Multi-Turn Chat, Inline Thinking/Steps, Diff Drawer */

(() => {
  "use strict";

  const DAG_NODES = [
    { id: "user", label: "User", x: 10, y: 92, w: 62, h: 36, role: "user" },
    { id: "planner", label: "Planner", x: 92, y: 92, w: 72, h: 36, role: "planner" },
    { id: "t_resource", label: "CPU", x: 188, y: 12, w: 68, h: 34, role: "resource_analyst" },
    { id: "t_disk", label: "Disk", x: 188, y: 60, w: 68, h: 34, role: "storage_analyst" },
    { id: "t_network", label: "Net", x: 188, y: 108, w: 68, h: 34, role: "network_analyst" },
    { id: "t_log", label: "Log", x: 188, y: 156, w: 68, h: 34, role: "log_analyst" },
    { id: "t_diag", label: "Diagnoser", x: 280, y: 92, w: 78, h: 36, role: "diagnoser" },
    { id: "t_review", label: "Reviewer", x: 378, y: 92, w: 74, h: 36, role: "reviewer" },
    { id: "t_report", label: "Reporter", x: 472, y: 92, w: 74, h: 36, role: "reporter" },
  ];
  const DAG_EDGES = [
    ["user", "planner"],
    ["planner", "t_resource"], ["planner", "t_disk"], ["planner", "t_network"], ["planner", "t_log"],
    ["t_resource", "t_diag"], ["t_disk", "t_diag"], ["t_network", "t_diag"], ["t_log", "t_diag"],
    ["t_diag", "t_review"], ["t_review", "t_diag"], ["t_review", "t_report"],
  ];

  const state = {
    overview: null,
    sessions: [],
    currentSessionId: null,
    currentSession: null,
    compareEnabled: false,
    streaming: false,
    drawerOpen: false,
    drawerTab: "diff",
    selectedDiffPath: null,
    effSrc: "live_direct",
    reportMode: "md",
    lastBundle: null,
    liveLogs: [],
    modelsLoaded: false,
    envLoaded: false,
    nodeStates: {},
    sse: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(s) {
    return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function toast(msg, ms = 2400) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = msg;
    $("toastHost").appendChild(el);
    setTimeout(() => el.remove(), ms);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, { headers: { "Content-Type": "application/json", ...(opts.headers || {}) }, ...opts });
    if (!res.ok) {
      let d = `HTTP ${res.status}`;
      try { const j = await res.json(); d = j.detail || j.error || d; } catch (_) {}
      throw new Error(d);
    }
    return res.json();
  }

  function renderMd(md) {
    if (!md) return "";
    const lines = String(md).split(/\r?\n/);
    let html = "", inList = false;
    const inline = (s) => esc(s)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/`((?:proc|disk|port|log|tcp|t_)[A-Za-z0-9_:#/.-]+)`/g, '<button class="ev-link" data-ev="$1">$1</button>')
      .replace(/`([^`]+)`/g, "<code>$1</code>");
    for (const line of lines) {
      if (line.startsWith("### ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h3>${inline(line.slice(4))}</h3>`; }
      else if (line.startsWith("## ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h2>${inline(line.slice(3))}</h2>`; }
      else if (line.startsWith("# ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h1>${inline(line.slice(2))}</h1>`; }
      else if (line.startsWith("> ")) { if (inList) { html += "</ul>"; inList = false; } html += `<blockquote>${inline(line.slice(2))}</blockquote>`; }
      else if (line.startsWith("- ")) { if (!inList) { html += "<ul>"; inList = true; } html += `<li>${inline(line.slice(2))}</li>`; }
      else if (!line.trim()) { if (inList) { html += "</ul>"; inList = false; } }
      else { if (inList) { html += "</ul>"; inList = false; } html += `<p>${inline(line)}</p>`; }
    }
    if (inList) html += "</ul>";
    return `<div class="md-view">${html}</div>`;
  }

  function bindEvidenceLinks(root) {
    root.querySelectorAll(".ev-link").forEach((b) => {
      b.addEventListener("click", () => {
        const ev = b.dataset.ev;
        if (ev) sendPrompt(`解释证据 ${ev} 的具体数值、来源与影响`);
      });
    });
  }

  // Shell controls
  function setDrawer(open, tab) {
    state.drawerOpen = open;
    $("appShell").classList.toggle("drawer-open", open);
    if (tab) switchDrawerTab(tab);
  }

  function switchDrawerTab(tab) {
    state.drawerTab = tab;
    document.querySelectorAll(".dr-tab").forEach((b) => b.classList.toggle("active", b.dataset.dtab === tab));
    ["diff", "trace", "report"].forEach((t) => $(`dtab-${t}`).classList.toggle("hidden", t !== tab));
    if (tab === "trace") { renderDag(); renderEfficiency(); renderMiniLogs(); }
    if (tab === "diff") { renderDiffDrawer(); loadSandbox(); }
    if (tab === "report") renderReportDrawer();
  }

  function toggleSidebar(collapse) {
    $("appShell").classList.toggle("sb-collapsed", collapse);
    $("expandSidebarBtn").classList.toggle("hidden", !collapse);
  }

  function updateContextPill() {
    const modeTxt = $("modeSelect").value === "replay_mock" ? "回放" : "AIOS";
    const sc = (state.overview?.scenarios || []).find((x) => x.id === $("scenarioSelect").value);
    $("contextPillText").textContent = `${modeTxt} · ${sc?.short || "组合故障"}`;
    const isMock = $("modeSelect").value === "replay_mock";
    $("composerHint").textContent = isMock
      ? "回放模拟仅用于验证流程与交互，非真实 GPU 性能 · 补丁默认仅预览，不修改宿主机"
      : "已连接真实 AIOS 内核模式 · 可在「模型与设置」进行三层链路体检";
  }

  // Sessions
  async function loadSessions() {
    const data = await api("/api/sessions");
    state.sessions = data.items || [];
    renderSessionList();
  }

  function renderSessionList() {
    const el = $("sessionList");
    if (!state.sessions.length) {
      el.innerHTML = '<div class="empty-muted">暂无历史会话</div>';
      return;
    }
    el.innerHTML = state.sessions.map((s) => `
      <div class="session-item ${s.id === state.currentSessionId ? "active" : ""}" data-sid="${esc(s.id)}">
        <span class="dot ${esc(s.status || "idle")}"></span>
        <span class="s-title">${esc(s.title || "新任务")}</span>
        <button class="s-del" data-del="${esc(s.id)}" title="删除">×</button>
      </div>`).join("");
    el.querySelectorAll(".session-item").forEach((row) => {
      row.addEventListener("click", (e) => {
        if (e.target.dataset.del) return;
        openSession(row.dataset.sid);
      });
    });
    el.querySelectorAll(".s-del").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const sid = btn.dataset.del;
        await api(`/api/sessions/${sid}`, { method: "DELETE" });
        if (state.currentSessionId === sid) { state.currentSessionId = null; state.currentSession = null; }
        await loadSessions();
        renderThread();
      });
    });
  }

  async function createNewSession() {
    const s = await api("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ title: "新诊断会话", scenario: $("scenarioSelect").value || "composed", mode: $("modeSelect").value || "replay_mock" }),
    });
    state.currentSessionId = s.id;
    state.currentSession = s;
    state.lastBundle = null;
    state.selectedDiffPath = null;
    state.nodeStates = {};
    await loadSessions();
    renderThread();
    renderDiffDrawer();
    $("composerInput").focus();
  }

  async function openSession(sid) {
    const s = await api(`/api/sessions/${sid}`);
    state.currentSessionId = s.id;
    state.currentSession = s;
    state.selectedDiffPath = (s.latest_diffs || [])[0]?.path || null;
    $("sessionTitle").textContent = s.title || "新任务";
    if (s.scenario) $("scenarioSelect").value = s.scenario;
    if (s.mode) $("modeSelect").value = s.mode;
    updateContextPill();
    if (s.last_bundle_id) {
      try { state.lastBundle = await api(`/api/runs/${s.last_bundle_id}`); } catch (_) { state.lastBundle = null; }
    } else {
      state.lastBundle = null;
    }
    renderSessionList();
    renderThread();
    renderDiffDrawer();
    renderReportDrawer();
  }

  // Thread rendering
  function renderStepHtml(st) {
    const icon = st.status === "done" ? "✓" : st.status === "failed" ? "✕" : st.status === "warn" ? "!" : "◌";
    const color = st.status === "done" ? "var(--success)" : st.status === "failed" ? "var(--danger)" : st.status === "warn" ? "var(--warn)" : "var(--accent)";
    const hasExtra = Boolean(st.think || st.detail);
    return `<div class="step-item">
      <div class="step-line">
        <span style="color:${color};font-weight:700;width:12px;text-align:center">${icon}</span>
        <span class="step-role">${esc(st.agent || st.kind)}</span>
        <span class="step-title">${esc(st.title)}</span>
        ${st.latency_ms != null ? `<span class="step-lat">${Number(st.latency_ms).toFixed(0)}ms</span>` : ""}
      </div>
      ${hasExtra ? `<div class="step-extra hidden">
        ${st.think ? `<div class="think-note">${esc(st.think)}</div>` : ""}
        ${st.detail ? `<div class="step-json">${esc(st.detail)}</div>` : ""}
      </div>` : ""}
    </div>`;
  }

  function renderDiffSummaryCard(diffs) {
    if (!diffs?.length) return "";
    const addSum = diffs.reduce((a, d) => a + (d.added || 0), 0);
    const delSum = diffs.reduce((a, d) => a + (d.removed || 0), 0);
    return `<div class="diff-card">
      <div class="diff-card-head">
        <span><strong>${diffs.length} 个建议变更</strong> <span class="d-add">+${addSum}</span> <span class="d-del">-${delSum}</span></span>
        <span class="badge warn">未修改宿主机</span>
      </div>
      ${diffs.map((d) => `<div class="diff-card-row" data-diff-path="${esc(d.path)}">
        <span class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(d.path)}</span>
        <span style="display:flex;align-items:center;gap:6px;flex-shrink:0">
          ${d.applied ? '<span class="badge pass">已写入沙盒</span>' : ""}
          <span class="d-add">+${d.added || 0}</span><span class="d-del">-${d.removed || 0}</span>
        </span>
      </div>`).join("")}
    </div>`;
  }

  function renderThread() {
    const msgs = state.currentSession?.messages || [];
    $("sessionTitle").textContent = state.currentSession?.title || "新任务";
    $("welcomeView").classList.toggle("hidden", msgs.length > 0);
    const diffsCount = (state.currentSession?.latest_diffs || []).length;
    $("diffCount").textContent = String(diffsCount);

    const html = msgs.map((m, idx) => {
      if (m.role === "user") {
        return `<div class="msg-user"><div class="bubble">${esc(m.content)}</div></div>`;
      }
      const steps = m.steps || [];
      const isLive = Boolean(m._live);
      const dur = m.meta?.duration_ms != null ? ` · ${(Number(m.meta.duration_ms) / 1000).toFixed(2)}s` : "";
      const summaryTxt = isLive
        ? `正在协同执行… (${steps.length} 个步骤)`
        : `思考与执行 · ${steps.length} 个步骤${dur}${m.simulated ? " · 回放模拟" : ""}`;
      const activityHtml = steps.length || m.thinking || isLive ? `
        <details class="activity-box" ${isLive ? "open" : ""}>
          <summary><span class="dot ${isLive ? "running" : "done"}"></span><span>${esc(summaryTxt)}</span><span class="caret">▾</span></summary>
          <div class="activity-steps">
            ${steps.map(renderStepHtml).join("")}
            ${!steps.length && m.thinking ? `<div class="think-note">${esc(m.thinking)}</div>` : ""}
          </div>
        </details>` : "";

      const cmpHtml = m.meta?.speedup ? `
        <div class="cmp-bar">
          <span>串/并行对比：加速比 <strong>${m.meta.speedup}×</strong> · 总耗时减少 <strong>-${m.meta.reduction_pct}%</strong>${m.simulated ? "（模拟）" : ""}</span>
          <button class="link-btn" data-open-trace="1">查看甘特图</button>
        </div>` : "";

      const suggHtml = idx === msgs.length - 1 && (m.suggestions || []).length && !isLive
        ? `<div class="suggestions">${m.suggestions.map((s) => `<button class="sugg-chip" data-sugg="${esc(s)}">${esc(s)}</button>`).join("")}</div>`
        : "";

      return `<div class="msg-assistant">
        <div class="ast-meta-row">
          <span class="ast-avatar">C</span>
          <strong>CoAgentOS</strong>
          ${m.simulated ? '<span class="badge warn">模拟</span>' : ""}
          ${m.meta?.audit_total ? `<span class="badge ${m.meta.audit_pass === m.meta.audit_total ? "pass" : "fail"}">审计 ${m.meta.audit_pass}/${m.meta.audit_total}</span>` : ""}
        </div>
        ${activityHtml}
        ${m.content ? renderMd(m.content) : ""}
        ${cmpHtml}
        ${renderDiffSummaryCard(m.diffs)}
        ${suggHtml}
      </div>`;
    }).join("");

    const box = $("messages");
    box.innerHTML = html;
    box.querySelectorAll(".step-line").forEach((el) => {
      el.addEventListener("click", () => {
        const extra = el.nextElementSibling;
        if (extra) extra.classList.toggle("hidden");
      });
    });
    box.querySelectorAll("[data-diff-path]").forEach((row) => {
      row.addEventListener("click", () => {
        state.selectedDiffPath = row.dataset.diffPath;
        setDrawer(true, "diff");
      });
    });
    box.querySelectorAll("[data-open-trace]").forEach((btn) => btn.addEventListener("click", () => setDrawer(true, "trace")));
    box.querySelectorAll("[data-sugg]").forEach((btn) => btn.addEventListener("click", () => sendPrompt(btn.dataset.sugg)));
    bindEvidenceLinks(box);
    $("threadScroll").scrollTop = $("threadScroll").scrollHeight;
  }

  // Send streaming multi-turn chat
  async function sendPrompt(textOverride, opts = {}) {
    if (state.streaming) return;
    const text = (textOverride ?? $("composerInput").value).trim();
    if (!text) return;
    if (!textOverride) { $("composerInput").value = ""; $("composerInput").style.height = "auto"; }

    if (!state.currentSessionId) await createNewSession();

    const mode = $("modeSelect").value;
    const scenario = opts.scenario || $("scenarioSelect").value;
    const compare = Boolean(opts.compare ?? state.compareEnabled);
    if (opts.scenario) $("scenarioSelect").value = opts.scenario;
    updateContextPill();

    state.streaming = true;
    $("sendBtn").disabled = true;
    state.nodeStates = { user: "done", planner: "running" };

    const cur = state.currentSession;
    cur.messages.push({ id: "tmp-u", role: "user", content: text, simulated: mode === "replay_mock" });
    const liveAst = { id: "tmp-a", role: "assistant", content: "", thinking: "", steps: [], diffs: [], suggestions: [], simulated: mode === "replay_mock", _live: true, meta: {} };
    cur.messages.push(liveAst);
    renderThread();

    try {
      const resp = await fetch(`/api/sessions/${state.currentSessionId}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          scenario,
          mode,
          compare,
          use_llm_plan: $("llmPlanToggle").checked,
          sim_delay_ms: 190,
          force_intent: opts.force_intent || null,
        }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);

      const reader = resp.body.getReader();
      const dec = new TextDecoder("utf-8");
      let buf = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";
        for (const chunk of parts) {
          const line = chunk.split("\n").find((l) => l.startsWith("data: "));
          if (!line) continue;
          const ev = JSON.parse(line.slice(6));
          handleChatEvent(ev, liveAst);
        }
      }
    } catch (err) {
      liveAst._live = false;
      liveAst.content = `请求失败：\`${err.message}\``;
      toast(`执行失败: ${err.message}`);
    } finally {
      state.streaming = false;
      $("sendBtn").disabled = false;
      await loadSessions();
      const matched = state.sessions.find((x) => x.id === state.currentSessionId);
      if (matched && state.currentSession) {
        state.currentSession.title = matched.title;
        $("sessionTitle").textContent = matched.title;
      }
      renderThread();
    }
  }

  function handleChatEvent(ev, liveAst) {
    const p = ev.payload || {};
    if (ev.type === "step_update" && p.step) {
      liveAst.steps.push(p.step);
      const raw = p.raw || {};
      if (raw.ev === "task_start" && raw.task) state.nodeStates[raw.task] = "running";
      if (raw.ev === "task_end" && raw.task) state.nodeStates[raw.task] = raw.state === "done" ? "done" : "failed";
      if (raw.ev === "plan_mode") state.nodeStates.planner = "done";
      if (state.drawerOpen && state.drawerTab === "trace") renderDag();
      renderThread();
    } else if (ev.type === "thinking_done" && p.text) {
      liveAst.thinking += (liveAst.thinking ? "\n" : "") + `[${p.agent}] ${p.text}`;
    } else if (ev.type === "file_diff" && p.diff) {
      if (!liveAst.diffs.some((d) => d.path === p.diff.path)) liveAst.diffs.push(p.diff);
      if (!state.selectedDiffPath) state.selectedDiffPath = p.diff.path;
      state.currentSession.latest_diffs = liveAst.diffs;
      $("diffCount").textContent = String(liveAst.diffs.length);
    } else if (ev.type === "assistant_msg" && p.message) {
      Object.assign(liveAst, p.message, { _live: false });
      if (p.bundle) {
        state.lastBundle = p.bundle;
        state.currentSession.latest_board = p.bundle.primary.board;
        state.currentSession.latest_report_md = p.bundle.primary.report_md;
        state.currentSession.latest_efficiency = p.bundle.efficiency;
        if (p.bundle.efficiency) state.effSrc = "latest";
      }
      if (liveAst.diffs?.length) {
        state.currentSession.latest_diffs = liveAst.diffs;
        state.selectedDiffPath = state.selectedDiffPath || liveAst.diffs[0].path;
        setDrawer(true, "diff");
      }
      renderReportDrawer();
      renderEfficiency();
    }
  }

  // Right Drawer: Diff viewer
  function renderDiffDrawer() {
    const diffs = state.currentSession?.latest_diffs || [];
    $("diffCount").textContent = String(diffs.length);
    const listEl = $("diffFileList");
    if (!diffs.length) {
      listEl.innerHTML = '<div class="empty-muted">暂无建议补丁。运行故障诊断后，补丁 Diff 会自动出现在这里。</div>';
      $("diffViewer").classList.add("hidden");
      return;
    }
    if (!state.selectedDiffPath || !diffs.some((d) => d.path === state.selectedDiffPath)) {
      state.selectedDiffPath = diffs[0].path;
    }
    listEl.innerHTML = diffs.map((d) => `
      <div class="file-row ${d.path === state.selectedDiffPath ? "active" : ""}" data-fpath="${esc(d.path)}">
        <span class="fpath">${esc(d.path)}</span>
        <span style="display:flex;gap:5px;flex-shrink:0">
          ${d.applied ? '<span class="badge pass">已应用</span>' : ""}
          <span class="d-add">+${d.added || 0}</span><span class="d-del">-${d.removed || 0}</span>
        </span>
      </div>`).join("");
    listEl.querySelectorAll(".file-row").forEach((r) => {
      r.addEventListener("click", () => { state.selectedDiffPath = r.dataset.fpath; renderDiffDrawer(); });
    });

    const cur = diffs.find((d) => d.path === state.selectedDiffPath);
    if (!cur) return;
    $("diffViewer").classList.remove("hidden");
    $("diffPath").textContent = cur.path;
    $("diffStats").innerHTML = `<span class="d-add">+${cur.added || 0}</span> <span class="d-del">-${cur.removed || 0}</span> · 风险 ${esc(cur.risk || "confirm")}`;
    $("diffSummary").textContent = cur.summary || "";
    $("applySandboxBtn").textContent = cur.applied ? "已写入沙盒" : "写入沙盒";
    $("applySandboxBtn").disabled = Boolean(cur.applied);
    $("diffCode").innerHTML = (cur.hunks || []).map((h) => {
      const prefix = h.type === "add" ? "+" : h.type === "del" ? "-" : h.type === "ctx" ? " " : "";
      return `<div class="diff-line ${esc(h.type)}"><span class="diff-ln">${h.old_ln ?? ""}</span><span class="diff-ln">${h.new_ln ?? ""}</span><span>${esc(prefix + (h.text ?? ""))}</span></div>`;
    }).join("") || `<div class="diff-line meta"><span class="diff-ln"></span><span class="diff-ln"></span><span>${esc(cur.diff || "")}</span></div>`;
  }

  async function loadSandbox() {
    try {
      const data = await api("/api/sandbox");
      const files = data.files || [];
      $("sandboxList").innerHTML = files.length
        ? files.map((f) => `<div class="file-row"><span class="fpath">${esc(f.path)}</span><span class="muted">${f.size_bytes ?? 0} B</span></div>`).join("")
        : '<div class="muted">尚无写入沙盒的文件。</div>';
    } catch (_) {}
  }

  // Right Drawer: DAG + Gantt + Report
  function renderDag() {
    const byId = Object.fromEntries(DAG_NODES.map((n) => [n.id, n]));
    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    const bg = dark ? "#161b22" : "#ffffff", idle = dark ? "#30363d" : "#d1d5db", fg = dark ? "#e6edf3" : "#111827";
    let svg = `<svg viewBox="0 0 558 202" xmlns="http://www.w3.org/2000/svg">`;
    for (const [a, b] of DAG_EDGES) {
      const na = byId[a], nb = byId[b];
      if (!na || !nb) continue;
      let d;
      if (a === "t_review" && b === "t_diag") {
        d = `M ${na.x + na.w / 2} ${na.y + na.h} C ${na.x + na.w / 2} ${na.y + na.h + 26}, ${nb.x + nb.w / 2} ${nb.y + nb.h + 26}, ${nb.x + nb.w / 2} ${nb.y + nb.h}`;
      } else {
        const sx = na.x + na.w, sy = na.y + na.h / 2, tx = nb.x, ty = nb.y + nb.h / 2, mx = (sx + tx) / 2;
        d = `M ${sx} ${sy} C ${mx} ${sy}, ${mx} ${ty}, ${tx} ${ty}`;
      }
      svg += `<path d="${d}" fill="none" stroke="${idle}" stroke-width="1.3"/>`;
    }
    for (const n of DAG_NODES) {
      const st = state.nodeStates[n.id] || "idle";
      const col = st === "done" ? "#059669" : st === "running" ? "#2563eb" : st === "failed" ? "#dc2626" : idle;
      svg += `<rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="7" fill="${bg}" stroke="${col}" stroke-width="${st === "idle" ? 1.1 : 1.8}"/>
        <text x="${n.x + n.w / 2}" y="${n.y + n.h / 2 + 4}" text-anchor="middle" font-size="10.5" font-weight="600" fill="${fg}">${n.label}</text>`;
    }
    svg += "</svg>";
    $("dagContainer").innerHTML = svg;
    const peak = state.lastBundle?.primary?.metrics?.peak_parallel;
    $("dagSummary").textContent = peak ? `8 角色 · 峰值并发 ${peak}` : "8 角色 · 4 路并行";
  }

  function renderEfficiency() {
    const arch = state.overview?.archived;
    if (!arch) return;
    let sMs = 0, pMs = 0, sp = 0, red = 0, hint = "赛题红线 ≥ 20%", sTasks = null, pTasks = null;
    if (state.effSrc === "latest") {
      if (state.lastBundle?.efficiency) {
        const e = state.lastBundle.efficiency;
        sMs = e.serial_ms; pMs = e.parallel_ms; sp = e.speedup; red = e.time_reduction_pct;
        hint = state.lastBundle.simulated ? `模拟对照 · Amdahl 上限 ${e.amdahl_max_4x}×` : `真实测量 · Amdahl 上限 ${e.amdahl_max_4x}×`;
        sTasks = state.lastBundle.serial?.intervals; pTasks = state.lastBundle.primary?.intervals;
      } else {
        hint = "本次会话未启用「串/并行对比」；勾选后重新诊断即可生成";
      }
    } else if (arch.live_direct) {
      const b = arch.live_direct, t = arch.live_direct_timeline;
      sMs = b.serial_mean_ms; pMs = b.parallel_mean_ms; sp = b.speedup; red = b.time_reduction_pct;
      hint = `Qwen3-8B T4 归档 · Amdahl 上限 ${t?.efficiency?.amdahl_max_4x || "—"}×`;
      sTasks = t?.serial_tasks; pTasks = t?.parallel_tasks;
    }
    $("effSerial").textContent = sMs ? `${(sMs / 1000).toFixed(2)}s` : "—";
    $("effParallel").textContent = pMs ? `${(pMs / 1000).toFixed(2)}s` : "—";
    $("effSpeedup").textContent = sp ? `${sp.toFixed(2)}×` : "—";
    $("effReduction").textContent = red ? `-${red.toFixed(1)}%` : "—";
    $("effThresholdFill").style.width = `${Math.min(100, Math.max(0, red))}%`;
    $("effMetaHint").textContent = hint;

    document.querySelectorAll("#effSourceGroup .seg").forEach((b) => b.classList.toggle("active", b.dataset.src === state.effSrc));
    renderGantt(sTasks, pTasks);

    const rows = arch.single_vs_multi?.rows || [];
    $("singleCompareBody").innerHTML = rows.map((r) =>
      `<tr><td>${esc(r.name)}</td><td class="mono">${r.avg_s != null ? r.avg_s.toFixed(2) + "s" : "OOM"}</td><td class="mono">${r.correct_pct}%</td><td class="mono">${r.coverage_pct}%</td></tr>`
    ).join("");
  }

  function renderGantt(serialTasks, parallelTasks) {
    if (!serialTasks?.length || !parallelTasks?.length) {
      $("ganttContainer").innerHTML = '<div class="empty-muted">暂无对照时间线</div>';
      return;
    }
    const order = ["t_resource", "t_disk", "t_network", "t_log", "t_diag", "t_review", "t_report"];
    const names = { t_resource: "CPU", t_disk: "Disk", t_network: "Net", t_log: "Log", t_diag: "Diag", t_review: "Rev", t_report: "Rep" };
    const cols = { t_resource: "#2563eb", t_disk: "#0d9488", t_network: "#4f46e5", t_log: "#7c3aed", t_diag: "#9333ea", t_review: "#d97706", t_report: "#059669" };
    const sMax = Math.max(...serialTasks.map((t) => t.end_ms), 1);
    const pMax = Math.max(...parallelTasks.map((t) => t.end_ms), 1);
    const xMax = Math.max(sMax, pMax) * 1.05;
    const W = 420, L = 40, R = 12, rowH = 17, gap = 22, top = 16, plotW = W - L - R, ph = order.length * rowH + 16, H = top + ph * 2 + gap + 18;
    const sc = plotW / xMax;
    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    const fg = dark ? "#e6edf3" : "#111827", sub = dark ? "#8b949e" : "#6b7280";

    let svg = `<svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">`;
    const px = L + pMax * sc;
    svg += `<line x1="${px}" y1="${top}" x2="${px}" y2="${H - 16}" stroke="${fg}" stroke-width="1" stroke-dasharray="3 3"/>`;
    const panel = (lbl, tasks, y0, tot) => {
      const mp = Object.fromEntries(tasks.map((t) => [t.task, t]));
      svg += `<text x="2" y="${y0 + 10}" font-size="10.5" font-weight="600" fill="${fg}">${lbl}</text><text x="${W - R}" y="${y0 + 10}" text-anchor="end" font-size="10" fill="${sub}" font-family="monospace">${tot.toFixed(0)}ms</text>`;
      order.forEach((tid, i) => {
        const y = y0 + 14 + i * rowH;
        svg += `<text x="${L - 5}" y="${y + 11}" text-anchor="end" font-size="9.5" fill="${sub}">${names[tid]}</text>`;
        const t = mp[tid];
        if (!t) return;
        svg += `<rect class="gbar" x="${L + t.start_ms * sc}" y="${y + 2}" width="${Math.max(t.duration_ms * sc, 2.5)}" height="11" rx="2" fill="${cols[tid]}" data-tip="${names[tid]} ${t.duration_ms.toFixed(1)}ms"/>`;
      });
    };
    panel("串行 Serial", serialTasks, top, sMax);
    panel("并行 Parallel", parallelTasks, top + ph + gap, pMax);
    svg += "</svg>";
    $("ganttContainer").innerHTML = svg;
    const tip = $("ganttTooltip");
    $("ganttContainer").querySelectorAll(".gbar").forEach((bar) => {
      bar.addEventListener("mouseenter", () => { tip.textContent = bar.dataset.tip; tip.classList.remove("hidden"); });
      bar.addEventListener("mousemove", (e) => { tip.style.left = `${e.clientX + 10}px`; tip.style.top = `${e.clientY - 26}px`; });
      bar.addEventListener("mouseleave", () => tip.classList.add("hidden"));
    });
  }

  function renderMiniLogs() {
    $("miniLogs").innerHTML = state.liveLogs.slice(-80).reverse().map((e) => {
      const d = e.data || {};
      const m = d.message || (d.ev === "msg" ? `${d.frm}→${d.to} (${d.kind})` : `${d.ev || e.channel}`);
      return `<div class="mlog">[${esc(e.source)}] ${esc(String(m).slice(0, 120))}</div>`;
    }).join("") || '<div class="muted">暂无事件</div>';
  }

  function renderReportDrawer() {
    const md = state.currentSession?.latest_report_md || "";
    const board = state.currentSession?.latest_board || {};
    $("inspectorReport").innerHTML = md ? renderMd(md) : '<div class="empty-muted">暂无诊断报告。</div>';
    $("boardJsonBox").textContent = JSON.stringify(board, null, 2);

    const p = state.lastBundle?.primary;
    if (p) {
      const reqs = (p.requirements || []).map((r) => `<li><span class="chk ${r.passed ? "pass" : "fail"}">${r.passed ? "✓" : "✕"}</span><div><strong>${esc(r.name)}</strong><div class="muted">${esc(r.detail)}</div></div></li>`).join("");
      const cors = (p.correctness || []).map((c) => `<li><span class="chk ${c.ok ? "pass" : "fail"}">${c.ok ? "✓" : "✕"}</span><div>${esc(c.text)}</div></li>`).join("");
      $("inspectorAudit").innerHTML = `<strong style="font-size:12px">赛题 5 项硬性检查</strong><ul class="check-list" style="margin:6px 0 12px">${reqs}</ul><strong style="font-size:12px">正确性与防幻觉审计</strong><ul class="check-list" style="margin-top:6px">${cors}</ul>`;
    } else {
      $("inspectorAudit").innerHTML = '<div class="empty-muted">运行诊断后自动核验。</div>';
    }
    document.querySelectorAll("#reportModeGroup .seg").forEach((b) => b.classList.toggle("active", b.dataset.rm === state.reportMode));
    $("inspectorReport").classList.toggle("hidden", state.reportMode !== "md");
    $("inspectorAudit").classList.toggle("hidden", state.reportMode !== "audit");
    $("boardJsonBox").classList.toggle("hidden", state.reportMode !== "board");
  }

  // Settings modal (lazy-loaded)
  function openSettings(tab = "endpoint") {
    const dlg = $("settingsModal");
    if (!dlg.open) dlg.showModal();
    switchModalTab(tab);
  }

  function switchModalTab(tab) {
    document.querySelectorAll(".m-tab").forEach((b) => b.classList.toggle("active", b.dataset.mtab === tab));
    ["endpoint", "download", "env"].forEach((t) => $(`mtab-${t}`).classList.toggle("hidden", t !== tab));
    if ((tab === "endpoint" || tab === "download") && !state.modelsLoaded) loadModels();
    if (tab === "env") loadEnv();
  }

  async function loadModels() {
    const data = await api("/api/models");
    state.modelsLoaded = true;
    const models = data.catalog?.models || [];
    const cur = $("dlRepoInput").value;
    $("modelCatalog").innerHTML = models.map((m) => `
      <div class="model-card ${cur === m.id ? "active" : ""}" data-id="${esc(m.id)}">
        <strong>${esc(m.name)}</strong>
        <div class="mono muted">${esc(m.quant)} · ~${m.size_gb}GB · VRAM≥${m.min_vram_gb}GB</div>
      </div>`).join("");
    $("modelCatalog").querySelectorAll(".model-card").forEach((el) => {
      el.addEventListener("click", () => {
        $("dlRepoInput").value = el.dataset.id;
        $("modelCatalog").querySelectorAll(".model-card").forEach((c) => c.classList.toggle("active", c === el));
        loadVllmCmd();
      });
    });
    const local = data.local_models || [];
    $("localModelsList").innerHTML = local.length
      ? local.map((m) => `<div class="env-row"><div class="env-row-top"><strong>${esc(m.name)}</strong><span class="badge ${m.ready ? "pass" : "warn"}">${m.size_gb}GB</span></div></div>`).join("")
      : `<div class="muted">未检测到本地权重（默认目录：${esc(data.models_dir)}）</div>`;
    updateDownloadUI(data.download);
    loadVllmCmd();
  }

  async function loadVllmCmd() {
    const res = await api(`/api/vllm-command?model_id=${encodeURIComponent($("dlRepoInput").value || "qwen3.5-9b-w4a16")}&gpu=${encodeURIComponent($("gpuProfileSelect").value || "t4")}`);
    $("vllmCmdBox").textContent = res.command;
  }

  function updateDownloadUI(st) {
    if (!st) return;
    $("dlStatusBadge").textContent = st.status === "downloading" ? "下载中" : st.status === "done" ? "已完成" : st.status === "error" ? "失败" : st.status === "dry_run" ? "预检完成" : "空闲";
    $("dlCancelBtn").classList.toggle("hidden", st.status !== "downloading");
    if (st.status !== "idle") {
      $("dlProgressPanel").classList.remove("hidden");
      $("dlProgressMsg").textContent = st.message || "处理中...";
      const pct = Number(st.pct || 0);
      $("dlProgressFill").style.width = `${pct}%`;
      $("dlProgressStats").textContent = st.total_mb ? `${pct.toFixed(1)}% · ${st.downloaded_mb || 0}/${st.total_mb} MB` : `${pct.toFixed(1)}%`;
    }
  }

  async function loadEnv() {
    const rep = await api("/api/env");
    state.envLoaded = true;
    const cls = { PASS: "pass", WARN: "warn", FAIL: "fail", SKIP: "neutral" };
    $("envChecksList").innerHTML = (rep.checks || []).map((c) => `
      <div class="env-row">
        <div class="env-row-top"><strong>${esc(c.label)}</strong><span class="badge ${cls[c.status] || "neutral"}">${c.status}</span></div>
        <div class="env-detail">${esc(c.detail)}</div>
        ${c.hint ? `<div class="env-hint">↳ ${esc(c.hint)}</div>` : ""}
      </div>`).join("");
  }

  function connectSSE() {
    if (state.sse) state.sse.close();
    const es = new EventSource("/api/events");
    state.sse = es;
    es.onopen = () => { $("sseDot").className = "dot online"; $("sseLabel").textContent = "已连接"; };
    es.onerror = () => { $("sseDot").className = "dot failed"; $("sseLabel").textContent = "重连中"; };
    es.onmessage = (e) => {
      try {
        const entry = JSON.parse(e.data);
        if (entry.channel === "hello") return;
        state.liveLogs.push(entry);
        if (state.liveLogs.length > 400) state.liveLogs.shift();
        if (state.drawerOpen && state.drawerTab === "trace") renderMiniLogs();
        if (entry.channel === "download") updateDownloadUI(entry.data);
      } catch (_) {}
    };
  }

  function bindEvents() {
    $("collapseSidebarBtn").addEventListener("click", () => toggleSidebar(true));
    $("expandSidebarBtn").addEventListener("click", () => toggleSidebar(false));
    $("brandHome").addEventListener("click", createNewSession);
    $("newSessionBtn").addEventListener("click", createNewSession);
    $("themeToggle").addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("coagent-theme", next);
      renderDag();
      renderEfficiency();
    });

    $("modelChipBtn").addEventListener("click", () => openSettings("endpoint"));
    $("openSettingsBtn").addEventListener("click", () => openSettings("endpoint"));
    $("closeSettingsBtn").addEventListener("click", () => $("settingsModal").close());
    document.querySelectorAll(".m-tab").forEach((b) => b.addEventListener("click", () => switchModalTab(b.dataset.mtab)));

    $("drawerToggleBtn").addEventListener("click", () => setDrawer(!state.drawerOpen));
    $("closeDrawerBtn").addEventListener("click", () => setDrawer(false));
    document.querySelectorAll(".dr-tab").forEach((b) => b.addEventListener("click", () => switchDrawerTab(b.dataset.dtab)));

    document.querySelectorAll(".starter").forEach((b) => {
      b.addEventListener("click", () => sendPrompt(b.dataset.prompt, {
        scenario: b.dataset.scenario,
        compare: b.dataset.compare === "1",
        force_intent: b.dataset.compare === "1" ? "compare" : "diagnose",
      }));
    });

    // Composer
    const input = $("composerInput");
    input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = `${Math.min(input.scrollHeight, 180)}px`; });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendPrompt(); } });
    $("sendBtn").addEventListener("click", () => sendPrompt());
    $("contextPillBtn").addEventListener("click", (e) => { e.stopPropagation(); $("contextPopover").classList.toggle("hidden"); });
    document.addEventListener("click", (e) => { if (!e.target.closest(".popover-anchor")) $("contextPopover").classList.add("hidden"); });
    $("modeSelect").addEventListener("change", updateContextPill);
    $("scenarioSelect").addEventListener("change", updateContextPill);
    $("comparePillBtn").addEventListener("click", () => {
      state.compareEnabled = !state.compareEnabled;
      $("comparePillBtn").setAttribute("aria-pressed", String(state.compareEnabled));
    });

    // Diff & Drawer actions
    $("copyDiffBtn").addEventListener("click", async () => {
      const cur = (state.currentSession?.latest_diffs || []).find((d) => d.path === state.selectedDiffPath);
      if (cur) { await navigator.clipboard.writeText(cur.diff || cur.after || ""); toast("已复制 Diff"); }
    });
    $("applySandboxBtn").addEventListener("click", async () => {
      if (!state.currentSessionId || !state.selectedDiffPath) return;
      try {
        const res = await api(`/api/sessions/${state.currentSessionId}/apply-patch`, { method: "POST", body: JSON.stringify({ path: state.selectedDiffPath }) });
        state.currentSession.latest_diffs = res.diffs;
        renderDiffDrawer();
        renderThread();
        loadSandbox();
        toast(`已安全写入沙盒：${res.path}`);
      } catch (err) { toast(`写入失败: ${err.message}`); }
    });
    $("browseConfigBtn").addEventListener("click", async () => {
      const data = await api("/api/workspace-file?path=config/aios.config.yaml");
      $("diffViewer").classList.remove("hidden");
      $("diffPath").textContent = data.path;
      $("diffStats").textContent = `只读预览 · ${data.total_lines} 行`;
      $("diffSummary").textContent = "仓库模板文件（只读浏览）";
      $("applySandboxBtn").disabled = true;
      $("applySandboxBtn").textContent = "只读";
      $("diffCode").innerHTML = data.content.split("\n").map((l, i) => `<div class="diff-line"><span class="diff-ln">${i + 1}</span><span class="diff-ln"></span><span>${esc(l)}</span></div>`).join("");
    });

    document.querySelectorAll("#effSourceGroup .seg").forEach((b) => b.addEventListener("click", () => { state.effSrc = b.dataset.src; renderEfficiency(); }));
    document.querySelectorAll("#reportModeGroup .seg").forEach((b) => b.addEventListener("click", () => { state.reportMode = b.dataset.rm; renderReportDrawer(); }));
    $("exportReportBtn").addEventListener("click", () => {
      const md = state.currentSession?.latest_report_md;
      if (!md) return toast("暂无报告");
      const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([md], { type: "text/markdown" })); a.download = "sysdoctor-report.md"; a.click();
    });
    $("exportLogsBtn").addEventListener("click", () => {
      const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([state.liveLogs.map((l) => JSON.stringify(l)).join("\n")], { type: "application/jsonl" })); a.download = "coagentos-trace.jsonl"; a.click();
    });

    // Settings modal actions
    $("gpuProfileSelect").addEventListener("change", loadVllmCmd);
    $("copyVllmBtn").addEventListener("click", async () => { await navigator.clipboard.writeText($("vllmCmdBox").textContent); toast("已复制 vLLM 命令"); });
    $("saveCfgBtn").addEventListener("click", async () => {
      const res = await api("/api/config", {
        method: "POST",
        body: JSON.stringify({
          llm_model: $("cfgModel").value.trim(), llm_base_url: $("cfgBaseUrl").value.trim(),
          kernel_url: $("cfgKernelUrl").value.trim(), llm_api_key: $("cfgApiKey").value.trim() || undefined,
          max_parallel: Number($("cfgMaxParallel").value), no_think: $("cfgNoThink").checked,
          strict_json: $("cfgStrictJson").checked, save_env_local: $("cfgSaveEnv").checked,
        }),
      });
      $("modelChipLabel").textContent = res.llm_model;
      toast("配置已保存并实时生效");
    });
    $("renderCfgBtn").addEventListener("click", async () => { const r = await api("/api/config/render", { method: "POST" }); toast(`已渲染：${r.path}`); });
    $("probeBtn").addEventListener("click", async () => {
      $("probeResults").innerHTML = '<div class="muted">正在体检…</div>';
      const res = await api("/api/probe", { method: "POST", body: JSON.stringify({ base_url: $("cfgBaseUrl").value.trim(), api_key: $("cfgApiKey").value.trim(), model: $("cfgModel").value.trim(), kernel_url: $("cfgKernelUrl").value.trim() }) });
      $("probeResults").innerHTML = (res.results || []).map((r) => `<div class="env-row"><div class="env-row-top"><strong>${esc(r.stage)}</strong><span class="badge ${r.status === "PASS" ? "pass" : r.status === "FAIL" ? "fail" : "neutral"}">${r.status}</span></div><div class="env-detail">${esc(r.detail)}</div>${r.hint ? `<div class="env-hint">↳ ${esc(r.hint)}</div>` : ""}</div>`).join("") + `<div class="muted" style="font-size:11.5px;margin-top:4px">${esc(res.comparison)}</div>`;
    });

    const dl = async (dryRun) => {
      await api("/api/models/download", { method: "POST", body: JSON.stringify({ model: $("dlRepoInput").value.trim(), source: $("dlSourceSelect").value, target_dir: $("dlTargetInput").value.trim(), token: $("dlTokenInput").value.trim(), dry_run: dryRun }) });
      toast(dryRun ? "正在预检大小…" : "已开始后台断点续传下载");
    };
    $("dlStartBtn").addEventListener("click", () => dl(false));
    $("dlDryRunBtn").addEventListener("click", () => dl(true));
    $("dlCancelBtn").addEventListener("click", async () => { await api("/api/models/cancel", { method: "POST" }); toast("已取消下载"); });
    $("recheckEnvBtn").addEventListener("click", loadEnv);
    $("initCacheBtn").addEventListener("click", async () => { await api("/api/setup/init-cache", { method: "POST" }); toast("已初始化 .coagent 缓存目录"); });
  }

  async function boot() {
    document.documentElement.setAttribute("data-theme", localStorage.getItem("coagent-theme") || "light");
    bindEvents();
    connectSSE();
    const ov = await api("/api/overview");
    state.overview = ov;
    $("modelChipLabel").textContent = ov.config.llm_model || "qwen3.5-9b";
    $("scenarioSelect").innerHTML = (ov.scenarios || []).map((s) => `<option value="${esc(s.id)}">${esc(s.label)}</option>`).join("");
    $("cfgModel").value = ov.config.llm_model;
    $("cfgBaseUrl").value = ov.config.llm_base_url;
    $("cfgKernelUrl").value = ov.config.kernel_url;
    $("cfgMaxParallel").value = ov.config.max_parallel;
    $("cfgNoThink").checked = ov.config.no_think;
    $("cfgStrictJson").checked = ov.config.strict_json;
    updateContextPill();
    state.sessions = ov.sessions || [];
    renderSessionList();
    renderDag();
    renderEfficiency();
  }

  boot().catch((err) => toast(`初始化失败: ${err.message}`));
})();
