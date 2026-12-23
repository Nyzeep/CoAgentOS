/* CoAgentOS Studio SPA — Live SSE Harness, DAG Topology, Gantt Compare & One-Click Model Ops */

(() => {
  "use strict";

  const PAGE_TITLES = {
    overview: "概览",
    harness: "协作运行台",
    efficiency: "性能对比",
    models: "模型与部署",
    setup: "环境诊断",
    logs: "实时日志",
  };

  const DAG_NODES = [
    { id: "user", label: "User", sub: "故障输入", x: 18, y: 120, w: 78, h: 48, role: "user" },
    { id: "planner", label: "Planner", sub: "拆解 / 调度", x: 124, y: 120, w: 96, h: 48, role: "planner" },
    { id: "t_resource", label: "Resource", sub: "CPU / 内存", x: 256, y: 16, w: 108, h: 48, role: "resource_analyst" },
    { id: "t_disk", label: "Storage", sub: "磁盘 / inode", x: 256, y: 82, w: 108, h: 48, role: "storage_analyst" },
    { id: "t_network", label: "Network", sub: "端口 / TCP", x: 256, y: 148, w: 108, h: 48, role: "network_analyst" },
    { id: "t_log", label: "Logs", sub: "模板压缩", x: 256, y: 214, w: 108, h: 48, role: "log_analyst" },
    { id: "t_diag", label: "Diagnoser", sub: "证据图根因", x: 404, y: 120, w: 108, h: 48, role: "diagnoser" },
    { id: "t_review", label: "Reviewer", sub: "Guard 审查", x: 546, y: 120, w: 104, h: 48, role: "reviewer" },
    { id: "t_report", label: "Reporter", sub: "可追溯报告", x: 682, y: 120, w: 96, h: 48, role: "reporter" },
  ];

  const DAG_EDGES = [
    ["user", "planner"],
    ["planner", "t_resource"], ["planner", "t_disk"], ["planner", "t_network"], ["planner", "t_log"],
    ["t_resource", "t_diag"], ["t_disk", "t_diag"], ["t_network", "t_diag"], ["t_log", "t_diag"],
    ["t_diag", "t_review"], ["t_review", "t_diag"], ["t_review", "t_report"],
  ];

  const ROLE_COLORS = {
    planner: "#2563eb",
    resource_analyst: "#0891b2",
    storage_analyst: "#0d9488",
    network_analyst: "#4f46e5",
    log_analyst: "#7c3aed",
    diagnoser: "#9333ea",
    reviewer: "#d97706",
    reporter: "#059669",
  };

  const state = {
    overview: null,
    models: null,
    env: null,
    effSrc: "live_direct",
    logs: [],
    logFilter: "all",
    logSearch: "",
    nodeStates: {},
    activeEdges: new Set(),
    selectedRole: null,
    agentSteps: [],
    lastBundle: null,
    sse: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, ms = 2800) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = msg;
    $("toastHost").appendChild(el);
    setTimeout(() => el.remove(), ms);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try { const j = await res.json(); detail = j.detail || j.error || detail; } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  function fmtTime(ts) {
    const d = new Date((ts || Date.now() / 1000) * 1000);
    return d.toTimeString().slice(0, 8);
  }

  function switchTab(tab) {
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    $("pageTitle").textContent = PAGE_TITLES[tab] || tab;
    if (tab === "setup") loadEnv();
    if (tab === "models") loadModels();
    if (tab === "efficiency") renderEfficiency();
    if (tab === "harness") renderDag();
    if (tab === "logs") renderLogs();
  }

  // Theme
  function initTheme() {
    const saved = localStorage.getItem("coagent-theme") || "light";
    document.documentElement.setAttribute("data-theme", saved);
    $("themeToggle").addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("coagent-theme", next);
      renderDag();
      renderEfficiency();
    });
  }

  // Safe lightweight Markdown renderer for SysDoctor reports
  function renderMarkdown(md) {
    if (!md) return '<div class="empty-state">暂无报告内容</div>';
    const lines = md.split(/\r?\n/);
    let html = '<div class="md-view">';
    let inList = false;
    const inline = (s) => esc(s)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/风险：safe/g, '风险：<span class="badge pass">safe</span>')
      .replace(/风险：confirm/g, '风险：<span class="badge warn">confirm</span>')
      .replace(/风险：deny/g, '风险：<span class="badge fail">deny</span>');

    for (const line of lines) {
      if (line.startsWith("# ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h1>${inline(line.slice(2))}</h1>`; }
      else if (line.startsWith("## ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h2>${inline(line.slice(3))}</h2>`; }
      else if (line.startsWith("### ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h3>${inline(line.slice(4))}</h3>`; }
      else if (line.startsWith("- ")) {
        if (!inList) { html += "<ul>"; inList = true; }
        html += `<li>${inline(line.slice(2))}</li>`;
      } else if (line.trim() === "") {
        if (inList) { html += "</ul>"; inList = false; }
      } else {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<p>${inline(line)}</p>`;
      }
    }
    if (inList) html += "</ul>";
    return html + "</div>";
  }

  // DAG Rendering
  function renderDag() {
    const byId = Object.fromEntries(DAG_NODES.map((n) => [n.id, n]));
    const W = 796, H = 282;
    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    const bgBox = dark ? "#161b22" : "#ffffff";
    const strokeIdle = dark ? "#30363d" : "#d1d5db";
    const edgeIdle = dark ? "#3a4351" : "#cbd5e1";
    const textMain = dark ? "#e6edf3" : "#111827";
    const textSub = dark ? "#8b949e" : "#6b7280";

    let svg = `<svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="${edgeIdle}"/>
        </marker>
        <marker id="arrActive" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="#2563eb"/>
        </marker>
      </defs>`;

    for (const [a, b] of DAG_EDGES) {
      const na = byId[a], nb = byId[b];
      if (!na || !nb) continue;
      const isBack = a === "t_review" && b === "t_diag";
      const key = `${a}->${b}`;
      const active = state.activeEdges.has(key);
      let d;
      if (isBack) {
        const sx = na.x + na.w / 2, sy = na.y + na.h;
        const tx = nb.x + nb.w / 2, ty = nb.y + nb.h;
        d = `M ${sx} ${sy} C ${sx} ${sy + 44}, ${tx} ${ty + 44}, ${tx} ${ty}`;
      } else {
        const sx = na.x + na.w, sy = na.y + na.h / 2;
        const tx = nb.x, ty = nb.y + nb.h / 2;
        const mx = (sx + tx) / 2;
        d = `M ${sx} ${sy} C ${mx} ${sy}, ${mx} ${ty}, ${tx} ${ty}`;
      }
      svg += `<path d="${d}" fill="none" stroke="${active ? "#2563eb" : edgeIdle}" stroke-width="${active ? 2 : 1.4}" class="${active ? "edge-active" : ""}" marker-end="url(#${active ? "arrActive" : "arr"})"/>`;
      if (isBack) {
        svg += `<text x="${(na.x + nb.x + nb.w) / 2 + 24}" y="${na.y + na.h + 36}" font-size="10" fill="${textSub}" text-anchor="middle">approve / notes</text>`;
      }
    }

    for (const n of DAG_NODES) {
      const st = state.nodeStates[n.id] || "idle";
      const selected = state.selectedRole === n.role;
      let badgeColor = strokeIdle;
      if (st === "done") badgeColor = "#059669";
      else if (st === "running") badgeColor = "#2563eb";
      else if (st === "failed") badgeColor = "#dc2626";
      else if (st === "skipped") badgeColor = "#d97706";

      svg += `<g class="dag-node ${st === "running" ? "node-running" : ""} ${selected ? "selected" : ""}" data-role="${n.role}">
        <rect class="node-box" x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="9" fill="${bgBox}" stroke="${st === "idle" ? strokeIdle : badgeColor}" stroke-width="${st === "idle" ? 1.2 : 1.8}"/>
        <circle cx="${n.x + 12}" cy="${n.y + 16}" r="3.5" fill="${st === "idle" ? (ROLE_COLORS[n.role] || "#94a3b8") : badgeColor}"/>
        <text x="${n.x + 21}" y="${n.y + 20}" font-size="12" font-weight="650" fill="${textMain}">${esc(n.label)}</text>
        <text x="${n.x + 12}" y="${n.y + 37}" font-size="10.5" fill="${textSub}">${esc(n.sub)}</text>
      </g>`;
    }
    svg += "</svg>";
    $("dagContainer").innerHTML = svg;

    $("dagContainer").querySelectorAll(".dag-node").forEach((el) => {
      el.addEventListener("click", () => {
        const r = el.dataset.role;
        state.selectedRole = state.selectedRole === r ? null : r;
        renderDag();
        renderHarnessStream();
      });
    });
  }

  // DeepSpeed-MII / Harness Stream Cards
  function upsertAgentStep(role, patch) {
    let step = state.agentSteps.find((s) => s.role === role);
    if (!step) {
      step = { role, status: "running", probes: [], guards: [], think: "", parsed: null, latency_ms: null, prompt_tok: 0, comp_tok: 0, tps: null, prefix_hash: "", simulated: false, schema: "" };
      state.agentSteps.push(step);
    }
    Object.assign(step, patch);
    renderHarnessStream();
  }

  function renderHarnessStream() {
    const items = state.selectedRole
      ? state.agentSteps.filter((s) => s.role === state.selectedRole)
      : state.agentSteps;
    $("streamCountPill").textContent = `${items.length} 个步骤`;
    if (!items.length) {
      $("harnessStream").innerHTML = '<div class="empty-state">点击「执行协同诊断」实时查看智能体推理链、探针调用与 JSON 契约输出。</div>';
      return;
    }
    $("harnessStream").innerHTML = items.map((s) => {
      const stCls = s.status === "done" || s.status === "ok" ? "pass" : s.status === "failed" ? "fail" : "accent";
      const stTxt = s.status === "done" || s.status === "ok" ? "PASS" : s.status === "failed" ? "FAIL" : "运行中";
      const probesHtml = (s.probes || []).map((p) =>
        `<span class="probe-chip">probe:${esc(p.sub)} · ${p.latency_ms ?? 0}ms · ${p.anomalies} 异常${p.replay ? " (回放)" : ""}</span>`
      ).join(" ");
      const guardsHtml = (s.guards || []).map((g) => {
        const gCls = g.level === "safe" ? "pass" : g.level === "deny" ? "fail" : "warn";
        const gLabel = g.level === "error" ? "unverified" : g.level;
        return `<span class="badge ${gCls}" title="${esc(g.reason || "")}">guard:${esc(gLabel)} · ${esc(g.cmd.slice(0, 34))}</span>`;
      }).join(" ");
      const thinkHtml = s.think
        ? `<details class="think-box" open><summary>◆ &lt;think&gt; 推理过程 ${s.simulated ? "(模拟)" : ""}</summary><p>${esc(s.think)}</p></details>`
        : "";
      const jsonHtml = s.parsed
        ? `<pre class="code-box small">${esc(JSON.stringify(s.parsed, null, 2))}</pre>`
        : "";
      const meta = [
        s.schema ? `schema:${s.schema}` : "",
        s.prefix_hash ? `kv:${s.prefix_hash}` : "",
        s.prompt_tok ? `in:${s.prompt_tok}` : "",
        s.comp_tok ? `out:${s.comp_tok}` : "",
        s.tps ? `${s.tps} tok/s` : "",
        s.latency_ms != null ? `${Number(s.latency_ms).toFixed(0)}ms` : "",
      ].filter(Boolean).join(" · ");
      return `<div class="agent-card">
        <div class="agent-card-head">
          <span class="role-tag" style="border-left:3px solid ${ROLE_COLORS[s.role] || "#64748b"}">${esc(s.role)}</span>
          <span class="badge ${stCls}">${stTxt}</span>
          ${s.simulated ? '<span class="badge warn">回放模拟</span>' : ""}
          <span class="agent-meta">${esc(meta)}</span>
        </div>
        <div class="agent-card-body">
          ${probesHtml || guardsHtml ? `<div style="display:flex;gap:6px;flex-wrap:wrap">${probesHtml}${guardsHtml}</div>` : ""}
          ${thinkHtml}
          ${jsonHtml}
        </div>
      </div>`;
    }).join("");
  }

  function handleTraceEvent(ev) {
    const kind = ev.ev;
    if (kind === "assign") {
      state.nodeStates[ev.task] = "running";
      state.activeEdges.add(`planner->${ev.task}`);
      upsertAgentStep(ev.agent, { status: "running" });
      renderDag();
    } else if (kind === "task_start" && ev.task) {
      state.nodeStates[ev.task] = "running";
      renderDag();
    } else if (kind === "task_end" && ev.task) {
      state.nodeStates[ev.task] = ev.state === "done" ? "done" : "failed";
      const map = { t_resource: "resource_analyst", t_disk: "storage_analyst", t_network: "network_analyst", t_log: "log_analyst", t_diag: "diagnoser", t_review: "reviewer", t_report: "reporter" };
      if (map[ev.task]) upsertAgentStep(map[ev.task], { status: ev.state });
      renderDag();
    } else if (kind === "msg") {
      if (ev.frm === "reviewer" && ev.to === "diagnoser") state.activeEdges.add("t_review->t_diag");
      if (ev.frm === "user" && ev.to === "planner") { state.nodeStates.user = "done"; state.nodeStates.planner = "running"; state.activeEdges.add("user->planner"); }
      renderDag();
    } else if (kind === "probe_done") {
      const step = state.agentSteps.find((s) => s.role === ev.name) || { role: ev.name, probes: [], guards: [], status: "running" };
      step.probes = [...(step.probes || []), ev];
      upsertAgentStep(ev.name, step);
    } else if (kind === "guard_check") {
      const step = state.agentSteps.find((s) => s.role === "reviewer") || { role: "reviewer", probes: [], guards: [], status: "running" };
      step.guards = [...(step.guards || []), ev];
      upsertAgentStep("reviewer", step);
    } else if (kind === "llm_call_start") {
      upsertAgentStep(ev.agent, {
        status: "running",
        schema: ev.schema,
        prefix_hash: ev.prefix_hash,
        prompt_tok: ev.prompt_tokens_est || 0,
        simulated: Boolean(ev.simulated),
      });
    } else if (kind === "llm_call_end") {
      upsertAgentStep(ev.agent, {
        status: ev.ok ? "ok" : "failed",
        schema: ev.schema,
        prefix_hash: ev.prefix_hash,
        prompt_tok: ev.prompt_tokens_est || 0,
        comp_tok: ev.completion_tokens_est || 0,
        tps: ev.tps_est || null,
        latency_ms: ev.latency_ms,
        think: ev.think_preview || "",
        parsed: ev.parsed || (ev.error ? { error: ev.error } : null),
        simulated: Boolean(ev.simulated),
      });
    } else if (kind === "plan_mode") {
      state.nodeStates.planner = "done";
      upsertAgentStep("planner", { status: "done", parsed: { mode: ev.mode, tasks: ev.tasks } });
      renderDag();
    }
  }

  function renderInspector(bundle) {
    if (!bundle) return;
    const primary = bundle.primary;
    $("inspectorReport").innerHTML = renderMarkdown(primary.report_md);
    $("boardJsonBox").textContent = JSON.stringify(primary.board || {}, null, 2);

    const reqHtml = (primary.requirements || []).map((r) =>
      `<li><span class="chk ${r.passed ? "pass" : "fail"}">${r.passed ? "✓" : "✕"}</span><div><strong>${esc(r.name)}</strong><span>${esc(r.detail)}</span></div></li>`
    ).join("");
    const corHtml = (primary.correctness || []).map((c) =>
      `<li><span class="chk ${c.ok ? "pass" : "fail"}">${c.ok ? "✓" : "✕"}</span><div><strong>${esc(c.text)}</strong></div></li>`
    ).join("");
    $("inspectorAudit").innerHTML = `
      <h4 style="margin:0 0 8px">赛题 5 项硬性检查</h4>
      <ul class="check-list">${reqHtml}</ul>
      <h4 style="margin:14px 0 8px">正确性与防幻觉审计</h4>
      <ul class="check-list">${corHtml}</ul>
    `;

    // Enrich agent cards with board outputs (diagnoser / reviewer / reporter)
    const b = primary.board || {};
    if (b.t_diag) upsertAgentStep("diagnoser", { status: b.t_diag.status || "ok", parsed: { root_causes: b.t_diag.root_causes, actions: b.t_diag.actions, observations: b.t_diag.observations } });
    if (b.t_review) upsertAgentStep("reviewer", { status: b.t_review.status || "ok", parsed: { verdict: b.t_review.verdict, issues: b.t_review.issues } });
    if (b.t_report) upsertAgentStep("reporter", { status: b.t_report.status || "ok", parsed: { summary: b.t_report.summary } });
  }

  // Gantt Timeline SVG
  function renderGantt(serialTasks, parallelTasks) {
    if (!serialTasks?.length || !parallelTasks?.length) {
      $("ganttContainer").innerHTML = '<div class="empty-state">暂无串/并行对照时间线。点击右上角「运行对比演示」即可生成。</div>';
      return;
    }
    const order = ["t_resource", "t_disk", "t_network", "t_log", "t_diag", "t_review", "t_report"];
    const names = { t_resource: "Resource", t_disk: "Storage", t_network: "Network", t_log: "Logs", t_diag: "Diagnoser", t_review: "Reviewer", t_report: "Reporter" };
    const colors = { t_resource: "#2563eb", t_disk: "#0d9488", t_network: "#4f46e5", t_log: "#7c3aed", t_diag: "#9333ea", t_review: "#d97706", t_report: "#059669" };

    const sMax = Math.max(...serialTasks.map((t) => t.end_ms), 1);
    const pMax = Math.max(...parallelTasks.map((t) => t.end_ms), 1);
    const xMax = Math.max(sMax, pMax) * 1.04;
    const W = 980, L = 110, R = 48, rowH = 24, gap = 36, top = 28;
    const plotW = W - L - R;
    const panelH = order.length * rowH + 26;
    const H = top + panelH * 2 + gap + 36;
    const scale = plotW / xMax;

    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    const textMain = dark ? "#e6edf3" : "#111827";
    const textSub = dark ? "#8b949e" : "#6b7280";
    const grid = dark ? "#2a313c" : "#e5e7eb";
    const alt = dark ? "#1c222b" : "#f8fafc";

    let svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" preserveAspectRatio="xMidYMid meet" xmlns="http://www.w3.org/2000/svg">`;
    for (let i = 0; i <= 5; i++) {
      const ms = (xMax * i) / 5;
      const gx = L + ms * scale;
      svg += `<line x1="${gx}" y1="${top}" x2="${gx}" y2="${H - 28}" stroke="${grid}" stroke-width="1"/>`;
      svg += `<text x="${gx}" y="${H - 10}" text-anchor="middle" font-size="11" fill="${textSub}" font-family="monospace">${ms.toFixed(0)}ms</text>`;
    }

    const px = L + pMax * scale;
    svg += `<line x1="${px}" y1="${top}" x2="${px}" y2="${H - 28}" stroke="${dark ? "#e6edf3" : "#334155"}" stroke-width="1.3" stroke-dasharray="5 4"/>`;
    svg += `<text x="${px - 5}" y="${top - 8}" text-anchor="end" font-size="10.5" fill="${textSub}" font-family="monospace">并行完成 ${pMax.toFixed(0)}ms</text>`;

    const drawPanel = (label, tasks, y0, total) => {
      const map = Object.fromEntries(tasks.map((t) => [t.task, t]));
      svg += `<text x="12" y="${y0 + 15}" font-size="12.5" font-weight="650" fill="${textMain}">${label}</text>`;
      svg += `<text x="${W - R}" y="${y0 + 15}" text-anchor="end" font-size="11.5" fill="${textSub}" font-family="monospace">${total.toFixed(0)} ms</text>`;
      order.forEach((tid, idx) => {
        const y = y0 + 24 + idx * rowH;
        if (idx % 2 === 0) svg += `<rect x="8" y="${y}" width="${W - 16}" height="${rowH}" fill="${alt}"/>`;
        svg += `<text x="${L - 12}" y="${y + 16}" text-anchor="end" font-size="11" fill="${textMain}">${names[tid]}</text>`;
        const t = map[tid];
        if (!t) return;
        const bx = L + t.start_ms * scale;
        const bw = Math.max(t.duration_ms * scale, 3);
        svg += `<rect class="g-bar" x="${bx}" y="${y + 4}" width="${bw}" height="15" rx="3" fill="${colors[tid]}" data-tip="${names[tid]}: ${t.start_ms.toFixed(1)} → ${t.end_ms.toFixed(1)} ms (${t.duration_ms.toFixed(1)} ms)"/>`;
      });
    };

    drawPanel("串行执行 (Serial)", serialTasks, top, sMax);
    drawPanel("并行执行 (Parallel)", parallelTasks, top + panelH + gap, pMax);
    svg += "</svg>";
    $("ganttContainer").innerHTML = svg;

    const tip = $("ganttTooltip");
    $("ganttContainer").querySelectorAll(".g-bar").forEach((bar) => {
      bar.addEventListener("mouseenter", (e) => { tip.textContent = bar.dataset.tip; tip.classList.remove("hidden"); });
      bar.addEventListener("mousemove", (e) => { tip.style.left = `${e.clientX + 12}px`; tip.style.top = `${e.clientY - 28}px`; });
      bar.addEventListener("mouseleave", () => tip.classList.add("hidden"));
    });
  }

  function renderEfficiency() {
    const arch = state.overview?.archived;
    if (!arch) return;
    let sMs = 0, pMs = 0, speedup = 0, red = 0, peak = 4, amdahl = 0, badge = "", sTasks = null, pTasks = null;

    if (state.effSrc === "latest" && state.lastBundle?.efficiency) {
      const e = state.lastBundle.efficiency;
      sMs = e.serial_ms; pMs = e.parallel_ms; speedup = e.speedup; red = e.time_reduction_pct;
      peak = e.parallel_peak_parallel; amdahl = e.amdahl_max_4x;
      badge = state.lastBundle.simulated ? "本次运行（模拟推理 · 非真实 GPU）" : "本次真实运行";
      sTasks = state.lastBundle.serial?.intervals;
      pTasks = state.lastBundle.primary?.intervals;
    } else if (state.effSrc === "live_bench" && arch.live_bench) {
      const b = arch.live_bench, t = arch.live_bench_timeline;
      sMs = b.serial_mean_ms; pMs = b.parallel_mean_ms; speedup = b.speedup; red = b.time_reduction_pct;
      amdahl = t?.efficiency?.amdahl_max_4x || 0;
      badge = "归档 · 固定回放 (Qwen3-8B / T4)";
      sTasks = t?.serial_tasks; pTasks = t?.parallel_tasks;
    } else if (arch.live_direct) {
      const b = arch.live_direct, t = arch.live_direct_timeline;
      sMs = b.serial_mean_ms; pMs = b.parallel_mean_ms; speedup = b.speedup; red = b.time_reduction_pct;
      amdahl = t?.efficiency?.amdahl_max_4x || 0;
      badge = "归档 · 实时探针 (Qwen3-8B / T4)";
      sTasks = t?.serial_tasks; pTasks = t?.parallel_tasks;
    }

    $("effSourceBadge").textContent = badge;
    $("effSerial").textContent = sMs ? `${(sMs / 1000).toFixed(2)}s` : "—";
    $("effParallel").textContent = pMs ? `${(pMs / 1000).toFixed(2)}s` : "—";
    $("effSpeedup").textContent = speedup ? `${speedup.toFixed(2)}×` : "—";
    $("effReduction").textContent = red ? `-${red.toFixed(1)}%` : "—";
    $("effAmdahlHint").textContent = amdahl ? `Amdahl 4× 理论上限 ${amdahl.toFixed(2)}×` : "Amdahl 理论上限 —";
    $("effThresholdFill").style.width = `${Math.min(100, Math.max(0, red))}%`;
    $("effPeakPill").textContent = `峰值并发 ${peak}`;
    renderGantt(sTasks, pTasks);

    const sRows = arch.single_vs_multi?.rows || [];
    $("singleCompareBody").innerHTML = sRows.map((r) =>
      `<tr><td><strong>${esc(r.name)}</strong></td><td class="mono">${r.avg_s != null ? r.avg_s.toFixed(2) + "s" : "—"}</td><td class="mono">${r.correct_pct}%</td><td class="mono">${r.coverage_pct}%</td><td>${esc(r.status)}</td></tr>`
    ).join("");

    const m = arch.matrix;
    if (m) {
      $("matrixBadge").textContent = `${m.correct} / ${m.scenarios} PASS`;
      $("matrixBody").innerHTML = (m.rows || []).map((r) =>
        `<tr><td><code>${esc(r.name)}</code></td><td>${esc(r.status)}</td><td><span class="badge ${r.correct ? "pass" : "fail"}">${r.correct ? "PASS" : "FAIL"}</span></td><td class="mono">${r.peak_parallel}</td><td class="mono">${r.root_causes}</td></tr>`
      ).join("");
    }
  }

  // Logs
  function appendLog(entry) {
    state.logs.push(entry);
    if (state.logs.length > 800) state.logs.shift();
    $("logBadge").textContent = String(state.logs.length);
    if ($("tab-logs").classList.contains("active")) renderLogs();
  }

  function renderLogs() {
    const q = state.logSearch.toLowerCase();
    const list = state.logs.filter((e) => {
      if (state.logFilter !== "all" && e.source !== state.logFilter && e.channel !== state.logFilter) return false;
      if (q && !JSON.stringify(e).toLowerCase().includes(q)) return false;
      return true;
    }).slice(-300);

    $("logStream").innerHTML = list.length
      ? list.map((e) => {
          const d = e.data || {};
          const msg = d.message || d.err || (d.ev === "msg" ? `${d.frm} → ${d.to} (${d.kind})` : JSON.stringify(d));
          return `<div class="log-line"><span class="log-ts">${fmtTime(e.ts)}</span><span class="log-src">${esc(e.source)}</span><span class="log-ev">${esc(d.ev || e.channel)}</span><span class="log-msg">${esc(String(msg).slice(0, 260))}</span></div>`;
        }).join("")
      : '<div class="empty-state">暂无匹配日志</div>';

    if ($("logAutoScroll").checked) {
      $("logStream").scrollTop = $("logStream").scrollHeight;
    }
  }

  // Data loaders
  async function loadOverview() {
    const data = await api("/api/overview");
    state.overview = data;
    $("headerModelPill").textContent = data.config.llm_model || "qwen3.5-9b";
    if (data.archived?.note) $("archiveNote").textContent = data.archived.note;

    const ld = data.archived?.live_direct;
    if (ld) {
      $("ovSpeedup").textContent = `${ld.speedup.toFixed(2)}×`;
      $("ovReduction").textContent = `-${ld.time_reduction_pct.toFixed(1)}%`;
      $("ovCorrect").textContent = `${ld.correct_runs}/${ld.runs.length}`;
    }

    const scenarios = data.scenarios || [];
    $("scenarioSelect").innerHTML = scenarios.map((s) => `<option value="${esc(s.id)}">${esc(s.label)}</option>`).join("");
    $("overviewScenarios").innerHTML = scenarios.slice(0, 5).map((s) =>
      `<button class="scenario-btn" data-sc="${esc(s.id)}"><span>${esc(s.label)}</span><span class="badge neutral">${esc(s.badge)}</span></button>`
    ).join("");
    $("overviewScenarios").querySelectorAll(".scenario-btn").forEach((b) => {
      b.addEventListener("click", () => {
        $("scenarioSelect").value = b.dataset.sc;
        const sc = scenarios.find((x) => x.id === b.dataset.sc);
        if (sc) $("questionInput").value = sc.question;
        switchTab("harness");
      });
    });

    // Hydrate config form
    const c = data.config;
    $("cfgModel").value = c.llm_model;
    $("cfgBaseUrl").value = c.llm_base_url;
    $("cfgKernelUrl").value = c.kernel_url;
    $("cfgMaxParallel").value = c.max_parallel;
    $("cfgNoThink").checked = c.no_think;
    $("cfgStrictJson").checked = c.strict_json;
    $("cfgSaveEnv").checked = true;
    renderEfficiency();
  }

  async function loadEnv() {
    try {
      const rep = await api("/api/env");
      state.env = rep;
      const clsMap = { PASS: "pass", WARN: "warn", FAIL: "fail", SKIP: "neutral" };
      $("overviewHealth").innerHTML = (rep.checks || []).slice(0, 6).map((c) =>
        `<div class="health-row"><span class="hlabel">${esc(c.label)}</span><span class="badge ${clsMap[c.status] || "neutral"}">${c.status}</span></div>`
      ).join("");
      $("envChecksList").innerHTML = (rep.checks || []).map((c) =>
        `<div class="env-row">
          <div class="env-row-top"><strong>${esc(c.label)}</strong><span class="badge ${clsMap[c.status] || "neutral"}">${c.status}</span></div>
          <div class="env-detail">${esc(c.detail)}</div>
          ${c.hint ? `<div class="env-hint">↳ ${esc(c.hint)}</div>` : ""}
        </div>`
      ).join("");
    } catch (err) {
      toast(`环境检测失败: ${err.message}`);
    }
  }

  async function loadModels() {
    if (!state.models) {
      $("modelCatalog").innerHTML = '<div class="skeleton">正在加载模型目录...</div>';
      $("vllmCmdBox").textContent = "加载中...";
    }
    const data = await api("/api/models");
    state.models = data;
    const models = data.catalog?.models || [];
    const cur = $("dlRepoInput").value;
    $("modelCatalog").innerHTML = models.map((m) =>
      `<div class="model-card ${cur === m.id ? "active" : ""}" data-id="${esc(m.id)}">
        <div class="model-card-top"><strong>${esc(m.name)}</strong><span class="badge accent">${esc(m.badge || m.quant)}</span></div>
        <div class="model-specs">${esc(m.quant)} · ~${m.size_gb} GB · VRAM ≥ ${m.min_vram_gb} GB</div>
        <p>${esc(m.summary)}</p>
      </div>`
    ).join("");
    $("modelCatalog").querySelectorAll(".model-card").forEach((el) => {
      el.addEventListener("click", () => {
        $("dlRepoInput").value = el.dataset.id;
        $("modelCatalog").querySelectorAll(".model-card").forEach((c) => c.classList.toggle("active", c === el));
        loadVllmCmd();
      });
    });

    const local = data.local_models || [];
    $("localModelsList").innerHTML = local.length
      ? local.map((m) => `<div class="health-row"><div><strong>${esc(m.name)}</strong> <span class="hval">${m.size_gb} GB · ${esc(m.source)}</span></div><span class="badge ${m.ready ? "pass" : "warn"}">${m.ready ? "就绪" : "未完成"}</span></div>`).join("")
      : `<div>尚未下载本地模型（默认目录：<code>${esc(data.models_dir)}</code>）</div>`;

    updateDownloadUI(data.download);
    loadVllmCmd();
  }

  async function loadVllmCmd() {
    const modelId = $("dlRepoInput").value || "qwen3.5-9b-w4a16";
    const gpu = $("gpuProfileSelect").value || "t4";
    const res = await api(`/api/vllm-command?model_id=${encodeURIComponent(modelId)}&gpu=${encodeURIComponent(gpu)}`);
    $("vllmCmdBox").textContent = res.command;
  }

  function updateDownloadUI(st) {
    if (!st) return;
    const panel = $("dlProgressPanel");
    const badge = $("dlStatusBadge");
    const cancelBtn = $("dlCancelBtn");
    badge.textContent = st.status === "downloading" ? "下载中" : st.status === "done" ? "已完成" : st.status === "error" ? "失败" : st.status === "dry_run" ? "预检完成" : "空闲";
    badge.className = `badge ${st.status === "done" ? "pass" : st.status === "error" ? "fail" : st.status === "downloading" ? "accent" : "neutral"}`;
    cancelBtn.classList.toggle("hidden", st.status !== "downloading");
    if (st.status !== "idle") {
      panel.classList.remove("hidden");
      $("dlProgressMsg").textContent = st.message || st.file || "处理中...";
      const pct = Number(st.pct || 0);
      $("dlProgressFill").style.width = `${pct}%`;
      $("dlProgressStats").textContent = st.total_mb ? `${pct.toFixed(1)}% · ${st.downloaded_mb || 0}/${st.total_mb} MB · ${st.speed_mb_s || 0} MB/s` : `${pct.toFixed(1)}%`;
    }
  }

  // Trigger run
  async function startRun() {
    state.nodeStates = { user: "running" };
    state.activeEdges = new Set();
    state.agentSteps = [];
    state.selectedRole = null;
    $("dagRunStatus").textContent = "执行中...";
    $("headerModePill").textContent = "执行中";
    renderDag();
    renderHarnessStream();

    const mode = $("modeSelect").value;
    $("runModeBadge").textContent = mode === "replay_mock" ? "模拟推理 · 非真实 GPU 性能" : "真实 AIOS 内核";
    $("runModeBadge").className = `badge ${mode === "replay_mock" ? "warn" : "pass"}`;

    try {
      await api("/api/run", {
        method: "POST",
        body: JSON.stringify({
          question: $("questionInput").value,
          scenario: $("scenarioSelect").value,
          mode,
          max_parallel: Number($("parallelSelect").value),
          compare: $("compareToggle").checked,
          use_llm_plan: $("llmPlanToggle").checked,
          sim_delay_ms: 220,
        }),
      });
      switchTab("harness");
    } catch (err) {
      toast(`启动失败: ${err.message}`);
    }
  }

  // SSE Stream
  function connectSSE() {
    if (state.sse) state.sse.close();
    const es = new EventSource("/api/events");
    state.sse = es;
    es.onopen = () => {
      $("sseDot").className = "dot online";
      $("sseLabel").textContent = "实时事件流已连接";
    };
    es.onerror = () => {
      $("sseDot").className = "dot offline";
      $("sseLabel").textContent = "事件流重连中...";
    };
    es.onmessage = (e) => {
      try {
        const entry = JSON.parse(e.data);
        if (entry.channel === "hello") return;
        appendLog(entry);
        if (entry.channel === "trace") handleTraceEvent(entry.data);
        if (entry.channel === "download") {
          updateDownloadUI(entry.data);
          if (entry.data?.status === "done") loadModels();
        }
        if (entry.channel === "run_state") {
          if (entry.data.state === "finished") {
            state.lastBundle = entry.data.bundle;
            $("dagRunStatus").textContent = entry.data.bundle.primary.status === "ok" ? "已完成 (PASS)" : "部分失败";
            $("headerModePill").textContent = entry.data.bundle.simulated ? "回放演示完成" : "真机运行完成";
            renderInspector(entry.data.bundle);
            if (entry.data.bundle.efficiency) {
              state.effSrc = "latest";
              document.querySelectorAll("#effSourceGroup .seg").forEach((b) => b.classList.toggle("active", b.dataset.src === "latest"));
              renderEfficiency();
              toast(`运行完成：加速比 ${entry.data.bundle.efficiency.speedup.toFixed(2)}×（-${entry.data.bundle.efficiency.time_reduction_pct.toFixed(1)}%）`);
            } else {
              toast("诊断运行完成");
            }
          } else if (entry.data.state === "error") {
            $("dagRunStatus").textContent = "错误";
            toast(`运行出错: ${entry.data.error}`);
          }
        }
      } catch (_) {}
    };
  }

  // Bind UI Events
  function bindEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));
    document.querySelectorAll("[data-goto]").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.goto)));
    document.querySelectorAll(".itab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".itab").forEach((b) => b.classList.toggle("active", b === btn));
        $("inspectorReport").classList.toggle("hidden", btn.dataset.itab !== "report");
        $("inspectorBoard").classList.toggle("hidden", btn.dataset.itab !== "board");
        $("inspectorAudit").classList.toggle("hidden", btn.dataset.itab !== "audit");
      });
    });

    $("quickRunBtn").addEventListener("click", () => { $("compareToggle").checked = true; startRun(); });
    $("runHarnessBtn").addEventListener("click", startRun);
    $("clearNodeFilter").addEventListener("click", () => { state.selectedRole = null; renderDag(); renderHarnessStream(); });
    $("refreshOverviewEnv").addEventListener("click", loadEnv);
    $("recheckEnvBtn").addEventListener("click", loadEnv);
    $("initCacheBtn").addEventListener("click", async () => { await api("/api/setup/init-cache", { method: "POST" }); toast("本地隔离缓存目录已就绪（.coagent/cache）"); });

    $("scenarioSelect").addEventListener("change", () => {
      const sc = state.overview?.scenarios?.find((x) => x.id === $("scenarioSelect").value);
      if (sc) $("questionInput").value = sc.question;
    });
    $("modeSelect").addEventListener("change", () => {
      const isMock = $("modeSelect").value === "replay_mock";
      $("runModeBadge").textContent = isMock ? "模拟推理 · 非真实 GPU 性能" : "真实 AIOS 内核";
      $("runModeBadge").className = `badge ${isMock ? "warn" : "pass"}`;
    });

    document.querySelectorAll("#effSourceGroup .seg").forEach((b) => {
      b.addEventListener("click", () => {
        state.effSrc = b.dataset.src;
        document.querySelectorAll("#effSourceGroup .seg").forEach((x) => x.classList.toggle("active", x === b));
        renderEfficiency();
      });
    });

    document.querySelectorAll("#logSourceFilter .seg").forEach((b) => {
      b.addEventListener("click", () => {
        state.logFilter = b.dataset.src;
        document.querySelectorAll("#logSourceFilter .seg").forEach((x) => x.classList.toggle("active", x === b));
        renderLogs();
      });
    });
    $("logSearch").addEventListener("input", (e) => { state.logSearch = e.target.value; renderLogs(); });
    $("clearLogsBtn").addEventListener("click", () => { state.logs = []; $("logBadge").textContent = "0"; renderLogs(); });
    $("exportLogsBtn").addEventListener("click", () => {
      const blob = new Blob([state.logs.map((l) => JSON.stringify(l)).join("\n")], { type: "application/jsonl" });
      const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "coagentos-trace.jsonl"; a.click();
    });

    $("exportReportBtn").addEventListener("click", () => {
      const md = state.lastBundle?.primary?.report_md;
      if (!md) return toast("暂无可导出的诊断报告");
      const blob = new Blob([md], { type: "text/markdown" });
      const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "sysdoctor-report.md"; a.click();
    });
    $("copyBoardBtn").addEventListener("click", async () => {
      await navigator.clipboard.writeText($("boardJsonBox").textContent);
      toast("已复制黑板 JSON");
    });

    // Model download & config
    $("gpuProfileSelect").addEventListener("change", loadVllmCmd);
    $("copyVllmBtn").addEventListener("click", async () => {
      await navigator.clipboard.writeText($("vllmCmdBox").textContent);
      toast("已复制 vLLM 启动命令");
    });
    const triggerDl = async (dryRun) => {
      try {
        await api("/api/models/download", {
          method: "POST",
          body: JSON.stringify({
            model: $("dlRepoInput").value.trim(),
            source: $("dlSourceSelect").value,
            target_dir: $("dlTargetInput").value.trim(),
            token: $("dlTokenInput").value.trim(),
            dry_run: dryRun,
          }),
        });
        toast(dryRun ? "正在预检仓库文件大小..." : "已启动后台断点续传下载");
      } catch (err) { toast(`操作失败: ${err.message}`); }
    };
    $("dlStartBtn").addEventListener("click", () => triggerDl(false));
    $("dlDryRunBtn").addEventListener("click", () => triggerDl(true));
    $("dlCancelBtn").addEventListener("click", async () => { await api("/api/models/cancel", { method: "POST" }); toast("已发送取消信号"); });

    $("saveCfgBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/config", {
          method: "POST",
          body: JSON.stringify({
            llm_model: $("cfgModel").value.trim(),
            llm_base_url: $("cfgBaseUrl").value.trim(),
            kernel_url: $("cfgKernelUrl").value.trim(),
            llm_api_key: $("cfgApiKey").value.trim() || undefined,
            max_parallel: Number($("cfgMaxParallel").value),
            no_think: $("cfgNoThink").checked,
            strict_json: $("cfgStrictJson").checked,
            save_env_local: $("cfgSaveEnv").checked,
          }),
        });
        $("headerModelPill").textContent = res.llm_model;
        toast("配置已更新并实时生效");
      } catch (err) { toast(`保存失败: ${err.message}`); }
    });
    $("renderCfgBtn").addEventListener("click", async () => {
      const res = await api("/api/config/render", { method: "POST" });
      toast(`已渲染: ${res.path}`);
    });
    $("probeBtn").addEventListener("click", async () => {
      $("probeResults").innerHTML = '<div class="skeleton">正在执行三层链路体检...</div>';
      try {
        const res = await api("/api/probe", {
          method: "POST",
          body: JSON.stringify({
            base_url: $("cfgBaseUrl").value.trim(),
            api_key: $("cfgApiKey").value.trim(),
            model: $("cfgModel").value.trim(),
            kernel_url: $("cfgKernelUrl").value.trim(),
          }),
        });
        $("probeResults").innerHTML = (res.results || []).map((r) =>
          `<div class="probe-row">
            <div class="env-row-top"><strong>${esc(r.stage)}</strong><span class="badge ${r.status === "PASS" ? "pass" : r.status === "FAIL" ? "fail" : "neutral"}">${r.status}${r.latency_ms != null ? ` · ${r.latency_ms}ms` : ""}</span></div>
            <div class="env-detail">${esc(r.detail)}</div>
            ${r.hint ? `<div class="phint">↳ ${esc(r.hint)}</div>` : ""}
          </div>`
        ).join("") + `<div class="env-detail" style="margin-top:4px">${esc(res.comparison)}</div>`;
      } catch (err) {
        $("probeResults").innerHTML = `<div class="probe-row"><span class="badge fail">ERROR</span> ${esc(err.message)}</div>`;
      }
    });
  }

  async function boot() {
    initTheme();
    bindEvents();
    renderDag();
    connectSSE();
    await Promise.all([loadOverview(), loadEnv(), loadModels()]);
    const hist = await api("/api/logs?limit=120");
    (hist.items || []).forEach(appendLog);
  }

  boot().catch((err) => toast(`初始化异常: ${err.message}`));
})();
