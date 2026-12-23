/**
 * CoAgentOS Studio — Theme-aware pure SVG benchmark chart renderer & exporter.
 *
 * Renders 4 publication-quality charts directly from GET /api/benchmarks/summary
 * with zero server CPU and zero external charting libraries:
 *   1. Serial vs Parallel latency bars (with speedup badges & >=20% redline note)
 *   2. Context Compression (Raw vs Packed chars across budgets + live fixture)
 *   3. Tail-Anomaly Recall (Legacy vs pack_context) & Wave-1 KV Prefix Share
 *   4. Safety Guardrail & Scenario Matrix summary bars
 *
 * Includes one-click SVG download and 2x Canvas PNG export in the browser.
 */
(() => {
  "use strict";

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function readPalette() {
    const cs = getComputedStyle(document.documentElement);
    const v = (name) => cs.getPropertyValue(name).trim();
    return {
      bg: v("--bg-elevated"),
      card: v("--bg-code"),
      fg: v("--text"),
      sub: v("--text-2"),
      muted: v("--text-3"),
      grid: v("--viz-grid"),
      accent: v("--accent-solid"),
      accentText: v("--accent-text"),
      ok: v("--ok"),
      warn: v("--warn"),
      err: v("--err"),
      think: v("--think"),
      neutral: v("--viz-node-idle"),
      fontSans: v("--font-sans") || "sans-serif",
      fontMono: v("--font-mono") || "monospace",
    };
  }

  function svgHeader(w, h, p, title) {
    return (
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" ` +
      `role="img" aria-label="${esc(title)}" style="font-family:${esc(p.fontSans)}">` +
      `<rect x="0" y="0" width="${w}" height="${h}" rx="10" fill="${esc(p.bg)}"/>`
    );
  }

  function renderSerialVsParallel(summary, p) {
    const W = 520, H = 224;
    const rows = [];
    const sp = summary?.serial_parallel || {};
    if (sp.live_direct?.serial_mean_ms && sp.live_direct?.parallel_mean_ms) {
      rows.push({
        label: "Qwen3-8B T4 真机",
        sub: "归档 3 轮均值",
        serial: sp.live_direct.serial_mean_ms,
        parallel: sp.live_direct.parallel_mean_ms,
        speedup: sp.live_direct.speedup,
        red: sp.live_direct.time_reduction_pct,
      });
    }
    if (sp.live_bench?.serial_mean_ms && sp.live_bench?.parallel_mean_ms) {
      rows.push({
        label: "T4 固定回放",
        sub: "归档 3 轮均值",
        serial: sp.live_bench.serial_mean_ms,
        parallel: sp.live_bench.parallel_mean_ms,
        speedup: sp.live_bench.speedup,
        red: sp.live_bench.time_reduction_pct,
      });
    }
    if (!rows.length) {
      return `${svgHeader(W, 120, p, "串并行对比")}<text x="${W / 2}" y="66" text-anchor="middle" font-size="13" fill="${esc(p.muted)}">暂无串/并行基准数据</text></svg>`;
    }

    const maxMs = Math.max(...rows.map((r) => Math.max(r.serial, r.parallel)), 1) * 1.18;
    const L = 148, R = 116, plotW = W - L - R;
    const rowH = 66, top = 56;
    const realH = Math.max(H, top + rows.length * rowH + 34);
    let body =
      svgHeader(W, realH, p, "串行 vs 并行耗时对比") +
      `<text x="18" y="28" font-size="14" font-weight="600" fill="${esc(p.fg)}">串行 vs 并行端到端耗时</text>` +
      `<text x="${W - 18}" y="28" text-anchor="end" font-size="11" fill="${esc(p.muted)}">赛题红线 ≥ 20%</text>` +
      `<g font-size="11" fill="${esc(p.sub)}">` +
        `<rect x="18" y="38" width="10" height="10" rx="2" fill="${esc(p.neutral)}"/>` +
        `<text x="33" y="47">串行 (1×)</text>` +
        `<rect x="98" y="38" width="10" height="10" rx="2" fill="${esc(p.accent)}"/>` +
        `<text x="113" y="47">并行 (4×)</text>` +
      `</g>`;

    for (let k = 0; k <= 4; k++) {
      const ms = (maxMs / 4) * k;
      const x = L + (ms / maxMs) * plotW;
      body +=
        `<line x1="${x.toFixed(1)}" y1="${top}" x2="${x.toFixed(1)}" y2="${realH - 26}" stroke="${esc(p.grid)}" stroke-width="1"/>` +
        `<text x="${x.toFixed(1)}" y="${realH - 10}" text-anchor="${k === 4 ? "end" : k === 0 ? "start" : "middle"}" font-size="10.5" fill="${esc(p.muted)}" style="font-family:${esc(p.fontMono)}">${Math.round(ms)}ms</text>`;
    }

    rows.forEach((r, idx) => {
      const y = top + idx * rowH + 8;
      const sw = Math.max(4, (r.serial / maxMs) * plotW);
      const pw = Math.max(4, (r.parallel / maxMs) * plotW);
      const spTxt = r.speedup ? `${Number(r.speedup).toFixed(2)}×` : "—";
      const redTxt = r.red != null ? `-${Number(r.red).toFixed(1)}%` : "—";
      body +=
        `<text x="18" y="${y + 16}" font-size="12" font-weight="600" fill="${esc(p.fg)}">${esc(r.label)}</text>` +
        `<text x="18" y="${y + 32}" font-size="11" fill="${esc(p.muted)}">${esc(r.sub)}</text>` +
        `<rect x="${L}" y="${y + 4}" width="${sw.toFixed(1)}" height="14" rx="3" fill="${esc(p.neutral)}"/>` +
        `<text x="${(L + sw + 6).toFixed(1)}" y="${y + 15}" font-size="10.5" fill="${esc(p.sub)}" style="font-family:${esc(p.fontMono)}">${r.serial.toFixed(0)}ms</text>` +
        `<rect x="${L}" y="${y + 24}" width="${pw.toFixed(1)}" height="14" rx="3" fill="${esc(p.accent)}"/>` +
        `<text x="${(L + pw + 6).toFixed(1)}" y="${y + 35}" font-size="10.5" font-weight="600" fill="${esc(p.accentText)}" style="font-family:${esc(p.fontMono)}">${r.parallel.toFixed(0)}ms</text>` +
        `<rect x="${W - 96}" y="${y + 10}" width="78" height="24" rx="12" fill="${esc(p.card)}" stroke="${esc(p.ok)}" stroke-width="1"/>` +
        `<text x="${W - 57}" y="${y + 26}" text-anchor="middle" font-size="11" font-weight="600" fill="${esc(p.ok)}" style="font-family:${esc(p.fontMono)}">${esc(spTxt)} ${esc(redTxt)}</text>`;
    });

    return body + "</svg>";
  }

  function renderContextCompression(summary, p) {
    const W = 520, H = 236;
    const cb = summary?.context_bench || {};
    const items = [];
    for (const row of (cb.budgets || [])) {
      items.push({
        label: `B=${row.budget}`,
        raw: Number(row.raw_chars || 0),
        packed: Number(row.packed_chars ?? row.pack_context_chars ?? 0),
        saved: Number(row.saved_pct ?? 0),
      });
    }
    if (cb.fixture_log?.raw_chars) {
      items.push({
        label: "真实日志",
        raw: Number(cb.fixture_log.raw_chars),
        packed: Number(cb.fixture_log.packed_chars || 0),
        saved: Number(cb.fixture_log.saved_pct || 0),
      });
    }
    if (!items.length) {
      return `${svgHeader(W, 120, p, "上下文压缩")}<text x="${W / 2}" y="66" text-anchor="middle" font-size="13" fill="${esc(p.muted)}">暂无上下文压缩基准数据</text></svg>`;
    }

    const maxV = Math.max(...items.map((x) => Math.max(x.raw, x.packed)), 1) * 1.15;
    const L = 58, R = 18, T = 56, B = 42, plotW = W - L - R, plotH = H - T - B;
    const step = plotW / items.length;
    const barW = Math.min(26, Math.max(12, step * 0.28));

    let body =
      svgHeader(W, H, p, "上下文压缩对比") +
      `<text x="18" y="28" font-size="14" font-weight="600" fill="${esc(p.fg)}">上下文压缩效果 (chars)</text>` +
      `<text x="${W - 18}" y="28" text-anchor="end" font-size="11" fill="${esc(p.muted)}">离线微基准 · 零模型幻觉</text>` +
      `<g font-size="11" fill="${esc(p.sub)}">` +
        `<rect x="18" y="38" width="10" height="10" rx="2" fill="${esc(p.neutral)}"/>` +
        `<text x="33" y="47">原始载荷</text>` +
        `<rect x="96" y="38" width="10" height="10" rx="2" fill="${esc(p.ok)}"/>` +
        `<text x="111" y="47">pack_context 压缩后</text>` +
      `</g>`;

    for (let k = 0; k <= 3; k++) {
      const val = (maxV / 3) * k;
      const y = T + plotH - (val / maxV) * plotH;
      body +=
        `<line x1="${L}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}" stroke="${esc(p.grid)}" stroke-width="1"/>` +
        `<text x="${L - 6}" y="${(y + 4).toFixed(1)}" text-anchor="end" font-size="10" fill="${esc(p.muted)}" style="font-family:${esc(p.fontMono)}">${val >= 1000 ? `${(val / 1000).toFixed(1)}k` : Math.round(val)}</text>`;
    }

    items.forEach((it, idx) => {
      const cx = L + step * idx + step / 2;
      const rh = Math.max(3, (it.raw / maxV) * plotH);
      const ph = Math.max(3, (it.packed / maxV) * plotH);
      const savedTxt = it.saved >= 0 ? `-${it.saved.toFixed(1)}%` : `+${Math.abs(it.saved).toFixed(1)}%`;
      const savedColor = it.saved >= 0 ? p.ok : p.sub;
      body +=
        `<rect x="${(cx - barW - 2).toFixed(1)}" y="${(T + plotH - rh).toFixed(1)}" width="${barW}" height="${rh.toFixed(1)}" rx="3" fill="${esc(p.neutral)}"/>` +
        `<rect x="${(cx + 2).toFixed(1)}" y="${(T + plotH - ph).toFixed(1)}" width="${barW}" height="${ph.toFixed(1)}" rx="3" fill="${esc(p.ok)}"/>` +
        `<text x="${cx.toFixed(1)}" y="${(T + plotH + 16).toFixed(1)}" text-anchor="middle" font-size="11" font-weight="500" fill="${esc(p.sub)}">${esc(it.label)}</text>` +
        `<text x="${cx.toFixed(1)}" y="${(T + plotH + 31).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="600" fill="${esc(savedColor)}" style="font-family:${esc(p.fontMono)}">${esc(savedTxt)}</text>`;
    });

    return body + "</svg>";
  }

  function renderRecallAndPrefix(summary, p) {
    const W = 520, H = 228;
    const cb = summary?.context_bench || {};
    const budgets = cb.budgets || [];
    const prefix = cb.shared_prefix || {};
    const domains = Object.entries(prefix.by_analyst || {});

    let body =
      svgHeader(W, H, p, "尾部异常召回率与共享 KV 前缀") +
      `<text x="18" y="28" font-size="14" font-weight="600" fill="${esc(p.fg)}">尾部异常召回率 &amp; Wave-1 共享前缀</text>` +
      `<text x="${W - 18}" y="28" text-anchor="end" font-size="11" fill="${esc(p.muted)}">25 项列表 #23–#25 异常</text>`;

    // Left panel: recall bars
    body += `<text x="18" y="54" font-size="11.5" font-weight="600" fill="${esc(p.sub)}">异常召回率 (Legacy vs Pack)</text>`;
    if (budgets.length) {
      budgets.slice(0, 4).forEach((b, i) => {
        const y = 68 + i * 36;
        const leg = Number(b.legacy_recall_pct ?? (b.legacy_recall != null ? b.legacy_recall * 100 : 0));
        const pk = Number(b.packed_recall_pct ?? (b.packed_recall != null ? b.packed_recall * 100 : 0));
        const barMax = 148;
        body +=
          `<text x="18" y="${y + 11}" font-size="11" fill="${esc(p.muted)}" style="font-family:${esc(p.fontMono)}">${esc(b.budget)}</text>` +
          `<rect x="64" y="${y + 2}" width="${barMax}" height="8" rx="3" fill="${esc(p.grid)}"/>` +
          `<rect x="64" y="${y + 2}" width="${Math.max(2, (leg / 100) * barMax).toFixed(1)}" height="8" rx="3" fill="${esc(p.err)}"/>` +
          `<text x="${64 + barMax + 6}" y="${y + 10}" font-size="10" fill="${esc(p.err)}" style="font-family:${esc(p.fontMono)}">${leg.toFixed(0)}%</text>` +
          `<rect x="64" y="${y + 14}" width="${barMax}" height="8" rx="3" fill="${esc(p.grid)}"/>` +
          `<rect x="64" y="${y + 14}" width="${Math.max(2, (pk / 100) * barMax).toFixed(1)}" height="8" rx="3" fill="${esc(p.ok)}"/>` +
          `<text x="${64 + barMax + 6}" y="${y + 22}" font-size="10" font-weight="600" fill="${esc(p.ok)}" style="font-family:${esc(p.fontMono)}">${pk.toFixed(0)}%</text>`;
      });
    } else {
      body += `<text x="18" y="106" font-size="12" fill="${esc(p.muted)}">暂无召回率数据</text>`;
    }

    // Divider
    body += `<line x1="264" y1="44" x2="264" y2="${H - 18}" stroke="${esc(p.grid)}" stroke-width="1"/>`;

    // Right panel: Wave-1 shared prefix byte share
    body += `<text x="282" y="54" font-size="11.5" font-weight="600" fill="${esc(p.sub)}">共享 KV 前缀字节占比</text>`;
    if (domains.length) {
      domains.slice(0, 4).forEach(([k, info], i) => {
        const y = 72 + i * 34;
        const pct = Number(info.byte_share_pct ?? info.pct ?? 0);
        const barMax = 128;
        body +=
          `<text x="282" y="${y + 11}" font-size="11" fill="${esc(p.sub)}">${esc(k)}</text>` +
          `<rect x="342" y="${y + 2}" width="${barMax}" height="10" rx="4" fill="${esc(p.grid)}"/>` +
          `<rect x="342" y="${y + 2}" width="${Math.max(3, (pct / 100) * barMax).toFixed(1)}" height="10" rx="4" fill="${esc(p.think)}"/>` +
          `<text x="${342 + barMax + 6}" y="${y + 11}" font-size="10.5" font-weight="600" fill="${esc(p.think)}" style="font-family:${esc(p.fontMono)}">${pct.toFixed(1)}%</text>`;
      });
      if (prefix.lcp_bytes) {
        body += `<text x="282" y="${H - 14}" font-size="10.5" fill="${esc(p.muted)}" style="font-family:${esc(p.fontMono)}">LCP ${prefix.lcp_chars || "?"} chars / ${prefix.lcp_bytes} bytes</text>`;
      }
    } else {
      body += `<text x="282" y="106" font-size="12" fill="${esc(p.muted)}">暂无前缀共享数据</text>`;
    }

    return body + "</svg>";
  }

  function renderGuardrailAndScenario(summary, p) {
    const W = 520, H = 200;
    const gm = summary?.guardrail_matrix || {};
    const sm = summary?.scenario_matrix || {};
    const bars = [];
    const catNames = { command_guard: "命令护栏", secret_and_traversal: "机密与越界", fault_injection: "故障注入" };
    if (sm.total || sm.scenarios) {
      bars.push({
        label: "场景正确性矩阵",
        passed: Number(sm.correct ?? sm.passed ?? 0),
        total: Number(sm.scenarios ?? sm.total ?? 0),
        color: p.accent,
      });
    }
    for (const [k, v] of Object.entries(gm.categories || {})) {
      bars.push({
        label: catNames[k] || k,
        passed: Number(v.passed || 0),
        total: Number(v.total || 0),
        color: p.ok,
      });
    }
    if (!bars.length) {
      return `${svgHeader(W, 120, p, "护栏与场景矩阵")}<text x="${W / 2}" y="66" text-anchor="middle" font-size="13" fill="${esc(p.muted)}">暂无护栏或矩阵数据</text></svg>`;
    }

    const rowH = 34;
    const realH = Math.max(H, 68 + bars.length * rowH + 18);
    let body =
      svgHeader(W, realH, p, "安全护栏与场景矩阵汇总") +
      `<text x="18" y="28" font-size="14" font-weight="600" fill="${esc(p.fg)}">安全护栏 &amp; 场景矩阵通过率</text>` +
      `<text x="${W - 18}" y="28" text-anchor="end" font-size="11" fill="${esc(p.muted)}">确定性自动化门禁</text>`;

    bars.forEach((b, idx) => {
      const y = 56 + idx * rowH;
      const pct = b.total > 0 ? (b.passed / b.total) * 100 : 0;
      const barW = 286;
      body +=
        `<text x="18" y="${y + 15}" font-size="12" fill="${esc(p.sub)}">${esc(b.label)}</text>` +
        `<rect x="136" y="${y + 5}" width="${barW}" height="12" rx="6" fill="${esc(p.grid)}"/>` +
        `<rect x="136" y="${y + 5}" width="${Math.max(4, (pct / 100) * barW).toFixed(1)}" height="12" rx="6" fill="${esc(pct >= 100 ? b.color : p.warn)}"/>` +
        `<text x="${136 + barW + 10}" y="${y + 15}" font-size="11" font-weight="600" fill="${esc(pct >= 100 ? b.color : p.warn)}" style="font-family:${esc(p.fontMono)}">${b.passed}/${b.total} (${pct.toFixed(0)}%)</text>`;
    });

    return body + "</svg>";
  }

  function downloadSvg(svgMarkup, filename = "coagentos-chart.svg") {
    const blob = new Blob([svgMarkup], { type: "image/svg+xml;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function downloadPng2x(svgMarkup, filename = "coagentos-chart.png") {
    return new Promise((resolve, reject) => {
      const vbMatch = svgMarkup.match(/viewBox="0 0 (\d+(?:\.\d+)?) (\d+(?:\.\d+)?)"/);
      const w = vbMatch ? Math.ceil(Number(vbMatch[1])) : 520;
      const h = vbMatch ? Math.ceil(Number(vbMatch[2])) : 240;
      const scale = 2;
      const blob = new Blob([svgMarkup], { type: "image/svg+xml;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const img = new Image();
      img.onload = () => {
        try {
          const canvas = document.createElement("canvas");
          canvas.width = w * scale;
          canvas.height = h * scale;
          const ctx = canvas.getContext("2d");
          ctx.scale(scale, scale);
          ctx.drawImage(img, 0, 0, w, h);
          URL.revokeObjectURL(url);
          canvas.toBlob((pngBlob) => {
            if (!pngBlob) return reject(new Error("PNG 编码失败"));
            const pUrl = URL.createObjectURL(pngBlob);
            const a = document.createElement("a");
            a.href = pUrl;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(pUrl), 1000);
            resolve();
          }, "image/png");
        } catch (err) {
          URL.revokeObjectURL(url);
          reject(err);
        }
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error("SVG 渲染为图片失败"));
      };
      img.src = url;
    });
  }

  function renderAll(summary) {
    const p = readPalette();
    return [
      { id: "serial_parallel", title: "串/并行耗时", svg: renderSerialVsParallel(summary, p) },
      { id: "context_compression", title: "上下文压缩", svg: renderContextCompression(summary, p) },
      { id: "recall_prefix", title: "召回率与 KV 前缀", svg: renderRecallAndPrefix(summary, p) },
      { id: "guardrail_matrix", title: "安全护栏与矩阵", svg: renderGuardrailAndScenario(summary, p) },
    ];
  }

  window.CoCharts = { renderAll, downloadSvg, downloadPng2x };
})();
