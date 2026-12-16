"use strict";

const state = {
  activeTab: "radar",
  nextDiscoverySec: 0,
  latestDiagnosticReport: "",
  balanceUsd: Number(localStorage.getItem("qpal_balance_usd")) || 20,
  riskPct: Number(localStorage.getItem("qpal_risk_pct")) || 2,
  lastRadarData: null,
};

function computeSafeSizing(coin) {
  const entry = Number(coin.entry_price);
  const sl = Number(coin.stop_loss);
  if (!Number.isFinite(entry) || !Number.isFinite(sl) || entry <= 0) {
    return null;
  }
  const slDistPct = Math.abs(entry - sl) / entry;
  if (slDistPct <= 0.0005) return null;

  // Realistic volatility-based leverage: keeps liquidation ~2x+ beyond SL (45% buffer / SL%)
  const rawLev = Math.floor(0.45 / slDistPct);
  const safeLev = Math.max(1, Math.min(20, rawLev));

  const balance = Math.max(1, Number(state.balanceUsd) || 20);
  const riskPct = Math.max(0.1, Number(state.riskPct) || 2);
  const riskUsd = balance * (riskPct / 100);
  const notionalUsd = riskUsd / slDistPct;
  const marginUsd = Math.min(balance, notionalUsd / safeLev);
  const effectiveNotional = marginUsd * safeLev;
  const minMarginFor5 = 5 / safeLev;
  const belowMinNotional = effectiveNotional < 5;

  return {
    safeLev,
    slPct: (slDistPct * 100).toFixed(2),
    riskUsd: riskUsd.toFixed(2),
    marginUsd: marginUsd.toFixed(2),
    notionalUsd: effectiveNotional.toFixed(2),
    minMarginFor5: minMarginFor5.toFixed(2),
    belowMinNotional,
  };
}

function fmtPrice(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "-";
  const n = Number(v);
  if (n >= 1000) return n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (n >= 1) return n.toFixed(4);
  return n.toFixed(6);
}

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  setTimeout(() => el.classList.remove("show"), 2600);
}

function computeProgressPct(coin) {
  const live = Number(coin.live_price);
  const sl = Number(coin.stop_loss);
  const tp2 = Number(coin.tp2);
  if (!Number.isFinite(live) || !Number.isFinite(sl) || !Number.isFinite(tp2) || tp2 === sl) return 0;
  const pct = ((live - sl) / (tp2 - sl)) * 100;
  return Math.max(0, Math.min(100, pct));
}

function renderRadar(data) {
  state.lastRadarData = data;
  const coins = data.active_coins || [];
  const counts = data.counts || { total: 0, open: 0, watching: 0 };
  document.getElementById("kpi-active").textContent = `${counts.total} / 20`;
  document.getElementById("kpi-open").textContent = String(counts.open);
  document.getElementById("kpi-watching").textContent = String(counts.watching);
  document.getElementById("kpi-scan-dur").textContent = `${Number(data.last_scan_duration_sec || 0).toFixed(2)}s`;
  state.nextDiscoverySec = Number(data.next_discovery_sec || 0);

  const grid = document.getElementById("radar-grid");
  if (!coins.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">
      <strong>No active coins qualified yet.</strong><br/>
      Click <em>Run 15m Discovery</em> to evaluate Binance Vision $5M+ USDT pairs across KALMAN_VR, BIPOWER_JUMP, and SHANNON_OFI.
    </div>`;
    return;
  }

  grid.innerHTML = coins.map((c) => {
    const isOpen = c.status === "OPEN";
    const dir = c.direction || "-";
    const dirClass = dir === "LONG" ? "long" : dir === "SHORT" ? "short" : "";
    const prog = computeProgressPct(c);
    const m = c.metrics || {};
    const checks = Array.isArray(c.confirmations) ? c.confirmations : [];

    const checkRows = checks.length
      ? checks.map((ck) => `
          <div class="check-row">
            <span class="check-name"><span class="dot ${ck.passed ? "pass" : "fail"}"></span>${esc(ck.name)}</span>
            <span class="check-detail">${esc(ck.detail)}</span>
          </div>`).join("")
      : `<div class="check-row"><span class="check-detail">Awaiting next 60s live confirmation scan...</span></div>`;

    return `
      <article class="coin-card ${isOpen ? "is-open" : ""}">
        <div class="card-head">
          <div>
            <div class="sym-title">${esc(c.symbol)}</div>
            <div class="badges">
              <span class="badge model">${esc(c.assigned_model)}</span>
              <span class="badge ${isOpen ? "open" : "watching"}">${esc(c.status)}</span>
              ${dir !== "-" ? `<span class="badge ${dirClass}">${esc(dir)}</span>` : ""}
              ${c.is_locked ? `<span class="badge lock">LOCKED</span>` : ""}
              ${c.is_tokenized_stock ? `<span class="badge stock">TOKENIZED</span>` : ""}
            </div>
          </div>
          <div class="price-hero">
            <div class="price-live">$${fmtPrice(c.live_price)}</div>
            <div class="pf-line">1Y PF ${Number(c.pf_1y).toFixed(2)} &bull; 6M ${Number(c.pf_6m).toFixed(2)} &bull; T:${c.trades_1y}</div>
          </div>
        </div>

        <div class="levels-grid">
          <div class="lvl-cell"><span>ENTRY</span><strong>${fmtPrice(c.entry_price)}</strong></div>
          <div class="lvl-cell lvl-sl"><span>SL (1.8&sigma;)</span><strong>${fmtPrice(c.stop_loss)}</strong></div>
          <div class="lvl-cell lvl-tp"><span>TP1 ${c.tp1_hit ? "(HIT)" : ""}</span><strong>${fmtPrice(c.tp1)}</strong></div>
          <div class="lvl-cell lvl-tp"><span>TP2 ${c.tp2_hit ? "(HIT)" : ""}</span><strong>${fmtPrice(c.tp2)}</strong></div>
        </div>

        <div class="progress-wrap">
          <div class="progress-bar"><div class="progress-fill" style="width:${prog.toFixed(1)}%"></div></div>
          <div class="progress-labels">
            <span>SL</span>
            <span>Confirmations: ${c.confirmations_pct}% (${esc(c.gate_state)})</span>
            <span>TP3 Trail: ${fmtPrice(c.tp3_trail_dist)}</span>
          </div>
        </div>

        <div class="checklist">${checkRows}</div>

        ${(() => {
          const sz = computeSafeSizing(c);
          if (!sz) return "";
          const levCls = sz.safeLev >= 12 ? "lev-warn" : "lev-safe";
          return `
            <div class="sizing-strip">
              <div class="lvl-cell"><span>SAFE LEV</span><strong class="${levCls}">${sz.safeLev}x</strong></div>
              <div class="lvl-cell"><span>MARGIN</span><strong>$${sz.marginUsd}</strong></div>
              <div class="lvl-cell"><span>SIZE</span><strong>$${sz.notionalUsd}</strong></div>
              <div class="lvl-cell"><span>SL DIST</span><strong>${sz.slPct}%</strong></div>
              ${sz.belowMinNotional ? `<div class="sizing-warn">Binance min order $5 &mdash; need min margin $${sz.minMarginFor5} at ${sz.safeLev}x</div>` : ""}
            </div>
          `;
        })()}

        <div class="physics-strip">
          <span>Z:<b>${m.z_kalman ?? "-"}</b></span>
          <span>VR4:<b>${m.vr_4 ?? "-"}</b></span>
          <span>&tau;<sub>1/2</sub>:<b>${m.ou_half_life ?? "-"}</b></span>
          <span>J:<b>${m.j_share ?? "-"}</b></span>
          <span>H:<b>${m.shannon_h ?? "-"}</b></span>
          <span>OFI6:<b>${m.ofi_6 ?? "-"}</b></span>
          <span>&sigma;<sub>BV</sub>:<b>${m.sigma_bv_pct ?? "-"}%</b></span>
        </div>

        <div class="reason-box">${esc(c.status_reason)}</div>

        <div style="display:flex;justify-content:flex-end;">
          <button class="btn danger" data-remove="${esc(c.symbol)}">Remove</button>
        </div>
      </article>
    `;
  }).join("");

  grid.querySelectorAll("button[data-remove]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const sym = btn.getAttribute("data-remove");
      await fetch(`/api/coins/${encodeURIComponent(sym)}`, { method: "DELETE" });
      showToast(`Removed ${sym}`);
      await refreshAll();
    });
  });
}

function renderSystem(sys) {
  state.latestDiagnosticReport = sys.diagnostic_report || "";
  state.nextDiscoverySec = Number(sys.next_discovery_sec || 0);

  const pill = document.getElementById("health-pill");
  pill.textContent = sys.health || "UNKNOWN";
  pill.className = "pill " + (sys.health === "HEALTHY" ? "ok" : sys.health === "DEGRADED" ? "warn" : "err");

  const chk = document.getElementById("chk-exclude-tokenized");
  if (chk) chk.checked = Boolean(sys.exclude_tokenized_stocks);

  document.getElementById("sys-health-kpis").innerHTML = `
    <div class="kpi-card"><div class="kpi-label">Overall Health</div><div class="kpi-val">${esc(sys.health)}</div><div class="kpi-sub">Port ${sys.port} &bull; v${esc(sys.version)}</div></div>
    <div class="kpi-card"><div class="kpi-label">Server Time</div><div class="kpi-val" style="font-size:13px;">${esc(sys.server_time_utc)}</div><div class="kpi-sub">Last Scan: ${Number(sys.last_scan_duration_sec || 0).toFixed(2)}s</div></div>
    <div class="kpi-card"><div class="kpi-label">Active OPEN / WATCH</div><div class="kpi-val">${sys.open_count} / ${sys.watching_count}</div><div class="kpi-sub">Total ${sys.active_count}/${sys.max_active_slots} slots</div></div>
    <div class="kpi-card"><div class="kpi-label">Active Cooldowns</div><div class="kpi-val">${sys.active_cooldowns_count}</div><div class="kpi-sub">24h Failed + 4h Missed</div></div>
  `;

  const d = sys.discovery_telemetry;
  if (d) {
    document.getElementById("sys-disc-meta").textContent = `Last Run: ${fmtTime(d.finished_at)} (${Number(d.duration_sec).toFixed(2)}s)`;
    document.getElementById("sys-disc-kpis").innerHTML = `
      <div class="kpi-card"><div class="kpi-label">Total $5M+ Pairs</div><div class="kpi-val">${d.total_5m_pairs}</div></div>
      <div class="kpi-card"><div class="kpi-label">Skipped Active</div><div class="kpi-val">${d.skipped_active}</div></div>
      <div class="kpi-card"><div class="kpi-label">Skipped Spike&ge;18%</div><div class="kpi-val">${d.skipped_spike}</div></div>
      <div class="kpi-card"><div class="kpi-label">Skipped FailedCD</div><div class="kpi-val">${d.skipped_failed_cd}</div></div>
      <div class="kpi-card"><div class="kpi-label">Skipped MissedCD</div><div class="kpi-val">${d.skipped_missed_cd}</div></div>
      <div class="kpi-card"><div class="kpi-label">Skipped Fund&ge;0.05%</div><div class="kpi-val">${d.skipped_funding || 0}</div></div>
      <div class="kpi-card"><div class="kpi-label">Evaluated / Added</div><div class="kpi-val">${d.evaluated_count} / ${(d.passed_symbols || []).length}</div></div>
    `;
    const passed = d.passed_symbols || [];
    document.getElementById("sys-passed-box").innerHTML = passed.length
      ? `<div class="reason-box"><strong>Passed &amp; Added:</strong> ${passed.map((p) => `${esc(p.symbol)} (${esc(p.model)}, 1Y PF ${p.pf_1y}, 6M PF ${p.pf_6m}, T:${p.trades_1y})`).join(" &bull; ")}</div>`
      : `<div class="reason-box"><strong>Passed &amp; Added:</strong> None in last discovery tick.</div>`;

    const rej = d.top_rejected || [];
    document.getElementById("sys-rejected-table").innerHTML = rej.length
      ? `<table><thead><tr><th>Symbol</th><th>Best Model</th><th>1Y PF</th><th>6M PF</th><th>Trades</th><th>Per-Model Rejection Breakdown</th></tr></thead><tbody>
        ${rej.map((r) => {
          const perModel = (r.models || []).map((m) => `${m.model}: 1Y=${m.pf_1y} 6M=${m.pf_6m} T=${m.trades_1y} [${m.reason}]`).join(" | ") || r.reason;
          return `<tr>
            <td class="mono"><strong>${esc(r.symbol)}</strong></td>
            <td class="mono">${esc(r.best_model)}</td>
            <td class="mono">${Number(r.pf_1y).toFixed(2)}</td>
            <td class="mono">${Number(r.pf_6m).toFixed(2)}</td>
            <td class="mono">${r.trades_1y}</td>
            <td class="mono wrap">${esc(perModel)}</td>
          </tr>`;
        }).join("")}
      </tbody></table>`
      : `<p style="color:var(--muted);margin:0;">No rejected coins recorded in last tick.</p>`;
  } else {
    document.getElementById("sys-disc-kpis").innerHTML = "";
    document.getElementById("sys-passed-box").innerHTML = `<div class="reason-box">No 15-minute discovery tick completed yet.</div>`;
    document.getElementById("sys-rejected-table").innerHTML = "";
  }

  const snaps = sys.active_snapshot || [];
  document.getElementById("sys-snapshot-table").innerHTML = snaps.length
    ? `<table><thead><tr><th>Symbol</th><th>Model</th><th>Status</th><th>Live</th><th>Entry</th><th>SL</th><th>TP1</th><th>Conf%</th><th>Gate</th><th>Exact Reason</th></tr></thead><tbody>
      ${snaps.map((s) => `<tr>
        <td class="mono"><strong>${esc(s.symbol)}</strong></td>
        <td class="mono">${esc(s.assigned_model)}</td>
        <td class="mono">${esc(s.status)} ${esc(s.direction)}${s.is_locked ? " [LOCK]" : ""}</td>
        <td class="mono">${fmtPrice(s.live_price)}</td>
        <td class="mono">${fmtPrice(s.entry_price)}</td>
        <td class="mono">${fmtPrice(s.stop_loss)}</td>
        <td class="mono">${fmtPrice(s.tp1)}</td>
        <td class="mono">${s.confirmations_pct}%</td>
        <td class="mono">${esc(s.gate_state)}</td>
        <td class="wrap">${esc(s.status_reason)}</td>
      </tr>`).join("")}
    </tbody></table>`
    : `<p style="color:var(--muted);margin:0;">No active coins in universe.</p>`;

  const evs = sys.universe_events || [];
  document.getElementById("sys-events-table").innerHTML = evs.length
    ? `<table><thead><tr><th>Time (UTC)</th><th>Event</th><th>Symbol</th><th>Model</th><th>Detail</th></tr></thead><tbody>
      ${evs.map((e) => `<tr>
        <td class="mono">${fmtTime(e.ts)}</td>
        <td class="mono">${esc(e.event_type)}</td>
        <td class="mono"><strong>${esc(e.symbol)}</strong></td>
        <td class="mono">${esc(e.model || "-")}</td>
        <td class="wrap">${esc(e.detail)}</td>
      </tr>`).join("")}
    </tbody></table>`
    : `<p style="color:var(--muted);margin:0;">No universe events logged yet.</p>`;

  const errs = sys.recent_errors || [];
  document.getElementById("sys-errors-table").innerHTML = errs.length
    ? `<table><thead><tr><th>Time (UTC)</th><th>Source</th><th>Message</th></tr></thead><tbody>
      ${errs.map((er) => `<tr>
        <td class="mono">${fmtTime(er.ts)}</td>
        <td class="mono">${esc(er.source)}</td>
        <td class="wrap" style="color:var(--red);">${esc(er.message)}</td>
      </tr>`).join("")}
    </tbody></table>`
    : `<p style="color:var(--green);margin:0;">Zero errors logged.</p>`;

  document.getElementById("sys-report-pre").textContent = state.latestDiagnosticReport;
}

function renderJournal(data) {
  const s = data.summary || { count: 0, wins: 0, losses: 0, win_rate_pct: 0, total_net_pnl_pct: 0 };
  document.getElementById("journal-kpis").innerHTML = `
    <div class="kpi-card"><div class="kpi-label">Closed Trades</div><div class="kpi-val">${s.count}</div></div>
    <div class="kpi-card"><div class="kpi-label">Wins / Losses</div><div class="kpi-val">${s.wins} / ${s.losses}</div></div>
    <div class="kpi-card"><div class="kpi-label">Win Rate</div><div class="kpi-val">${s.win_rate_pct}%</div></div>
    <div class="kpi-card"><div class="kpi-label">Cumulative Net PnL</div><div class="kpi-val" style="color:${s.total_net_pnl_pct >= 0 ? "var(--green)" : "var(--red)"}">${s.total_net_pnl_pct >= 0 ? "+" : ""}${s.total_net_pnl_pct}%</div></div>
  `;
  const trades = data.trades || [];
  document.getElementById("journal-table").innerHTML = trades.length
    ? `<table><thead><tr><th>Closed (UTC)</th><th>Symbol</th><th>Model</th><th>Dir</th><th>Entry</th><th>Exit</th><th>Reason</th><th>Net PnL</th></tr></thead><tbody>
      ${trades.map((t) => `<tr>
        <td class="mono">${fmtTime(t.closed_at)}</td>
        <td class="mono"><strong>${esc(t.symbol)}</strong></td>
        <td class="mono">${esc(t.assigned_model)}</td>
        <td class="mono">${esc(t.direction)}</td>
        <td class="mono">${fmtPrice(t.entry_price)}</td>
        <td class="mono">${fmtPrice(t.exit_price)}</td>
        <td class="mono">${esc(t.exit_reason)}</td>
        <td class="mono" style="color:${t.net_pnl_pct >= 0 ? "var(--green)" : "var(--red)"}">${t.net_pnl_pct >= 0 ? "+" : ""}${Number(t.net_pnl_pct).toFixed(2)}%</td>
      </tr>`).join("")}
    </tbody></table>`
    : `<p style="color:var(--muted);margin:0;">No closed trades recorded yet.</p>`;
}

async function refreshAll() {
  try {
    const [radarRes, sysRes, tradesRes] = await Promise.all([
      fetch("/api/radar"),
      fetch("/api/system-status"),
      fetch("/api/trades"),
    ]);
    if (radarRes.ok) renderRadar(await radarRes.json());
    if (sysRes.ok) renderSystem(await sysRes.json());
    if (tradesRes.ok) renderJournal(await tradesRes.json());
  } catch (err) {
    console.error("Refresh failed:", err);
  }
}

async function runOnDemandBacktest() {
  const input = document.getElementById("bt-symbol");
  const out = document.getElementById("bt-result");
  const btn = document.getElementById("btn-run-bt");
  const sym = (input.value || "BTCUSDT").trim().toUpperCase();
  btn.disabled = true;
  out.innerHTML = `<p style="color:var(--cyan);">Fetching 2190 &times; 4H Binance Vision bars for ${esc(sym)} and running 3 pure-math models...</p>`;
  try {
    const res = await fetch(`/api/backtest/${encodeURIComponent(sym)}`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Backtest failed");
    const badge = data.passed
      ? `<span class="badge open">PASSED &rarr; ASSIGNED ${esc(data.assigned_model)}</span>`
      : `<span class="badge short">REJECTED (No model met 1Y&ge;1.30, 6M&ge;1.15, T&ge;10)</span>`;
    out.innerHTML = `
      <div style="margin-bottom:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
        <strong class="mono">${esc(data.symbol)}</strong>
        <span class="pill">${data.bars_available} 4H bars</span>
        ${badge}
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Physics Model</th><th>Status</th><th>1Y PF</th><th>6M PF</th><th>1Y Trades</th><th>Win Rate</th><th>1Y Net Ret</th><th>Max DD</th><th>Reason</th></tr></thead>
          <tbody>
            ${(data.models || []).map((m) => `<tr>
              <td class="mono"><strong>${esc(m.model)}</strong></td>
              <td><span class="badge ${m.passed ? "open" : "short"}">${m.passed ? "PASS" : "FAIL"}</span></td>
              <td class="mono">${Number(m.pf_1y).toFixed(2)}</td>
              <td class="mono">${Number(m.pf_6m).toFixed(2)}</td>
              <td class="mono">${m.trades_1y}</td>
              <td class="mono">${Number(m.win_rate_1y).toFixed(1)}%</td>
              <td class="mono">${Number(m.net_return_1y_pct).toFixed(2)}%</td>
              <td class="mono">${Number(m.max_drawdown_1y_pct).toFixed(2)}%</td>
              <td class="mono wrap">${esc(m.rejection_reason)}</td>
            </tr>`).join("")}
          </tbody>
        </table>
      </div>
    `;
  } catch (err) {
    out.innerHTML = `<p style="color:var(--red);">${esc(err.message)}</p>`;
  } finally {
    btn.disabled = false;
  }
}

function wireUI() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-tab");
      state.activeTab = target;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${target}`));
    });
  });

  document.getElementById("btn-scan-now").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await fetch("/api/scan-now", { method: "POST" });
      showToast("Live physics scan complete");
      await refreshAll();
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-discover-now").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    showToast("Running 15m Binance Vision discovery...");
    try {
      const res = await fetch("/api/discover-now", { method: "POST" });
      if (res.ok) {
        showToast("Discovery tick finished");
      } else {
        showToast("Discovery error — check System tab");
      }
      await refreshAll();
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-run-bt").addEventListener("click", runOnDemandBacktest);

  document.getElementById("btn-copy-report").addEventListener("click", async () => {
    const text = state.latestDiagnosticReport || document.getElementById("sys-report-pre").textContent;
    try {
      await navigator.clipboard.writeText(text);
      showToast("Flight Recorder report copied!");
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      showToast("Flight Recorder report copied!");
    }
  });

  document.getElementById("chk-exclude-tokenized").addEventListener("change", async (e) => {
    await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ exclude_tokenized_stocks: e.target.checked }),
    });
    showToast("Discovery filter updated");
    await refreshAll();
  });

  setInterval(() => {
    if (state.nextDiscoverySec > 0) state.nextDiscoverySec -= 1;
    const m = Math.floor(state.nextDiscoverySec / 60);
    const s = String(state.nextDiscoverySec % 60).padStart(2, "0");
    const el = document.getElementById("timer-pill");
    if (el) el.textContent = `15m Disc: ${m}:${s}`;
  }, 1000);

  setInterval(refreshAll, 30000);

  const balInp = document.getElementById("inp-balance");
  const riskInp = document.getElementById("inp-risk-pct");
  if (balInp) {
    balInp.value = String(state.balanceUsd);
    balInp.addEventListener("input", () => {
      const v = Number(balInp.value);
      if (Number.isFinite(v) && v > 0) {
        state.balanceUsd = v;
        localStorage.setItem("qpal_balance_usd", String(v));
        if (state.lastRadarData) renderRadar(state.lastRadarData);
      }
    });
  }
  if (riskInp) {
    riskInp.value = String(state.riskPct);
    riskInp.addEventListener("input", () => {
      const v = Number(riskInp.value);
      if (Number.isFinite(v) && v > 0) {
        state.riskPct = v;
        localStorage.setItem("qpal_risk_pct", String(v));
        if (state.lastRadarData) renderRadar(state.lastRadarData);
      }
    });
  }

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
}

document.addEventListener("DOMContentLoaded", () => {
  wireUI();
  refreshAll();
});
