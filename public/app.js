"use strict";

const PAPER_BETS_KEY = "nba_ev_paper_bets_v1";
let currentGames = [];
let expandedKeys = new Set();

function fmtPct(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  return `${(Number(val) * 100).toFixed(digits)}%`;
}

function fmtSignedPct(val, digits = 2) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const num = Number(val) * 100;
  const sign = num > 0 ? "+" : "";
  return `${sign}${num.toFixed(digits)}%`;
}

function fmtAmerican(val) {
  if (val === null || val === undefined) return "--";
  const n = Number(val);
  return n > 0 ? `+${n}` : `${n}`;
}

function fmtUsd(val) {
  if (val === null || val === undefined) return "--";
  const n = Number(val);
  if (n >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `$${(n / 1e3).toFixed(1)}k`;
  return `$${n.toFixed(0)}`;
}

function fmtHkt(utcIso) {
  if (!utcIso) return "--";
  const d = new Date(utcIso);
  if (Number.isNaN(d.getTime())) return utcIso;
  return new Intl.DateTimeFormat("zh-HK", {
    timeZone: "Asia/Hong_Kong",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

function escHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function renderSourceLights(sources) {
  const container = document.getElementById("source-lights");
  const entries = [
    ["ESPN", sources?.espn],
    ["Polymarket", sources?.polymarket],
    ["Kalshi", sources?.kalshi],
    ["Yahoo Odds", sources?.odds_scraper],
  ];
  container.innerHTML = entries
    .map(([label, meta]) => {
      const errs = meta?.errors?.length || 0;
      const count = meta?.count ?? 0;
      let cls = "dot-ok";
      if (errs > 0 && count === 0) cls = "dot-err";
      else if (errs > 0 || count === 0) cls = "dot-warn";
      return `<span class="light-pill"><span class="dot ${cls}"></span><span>${label}</span><span class="mono muted">${count}</span></span>`;
    })
    .join("");
}

function renderTopSummary(today) {
  document.getElementById("slate-date").textContent = today.slate_date_et || "--";
  document.getElementById("updated-hkt").textContent = fmtHkt(today.generated_at_utc);
  renderSourceLights(today.meta?.sources);

  const games = today.games || [];
  let top = null;
  for (const g of games) {
    const ev = g.analytics?.ev_vs_pm?.best;
    if (ev !== null && ev !== undefined && (top === null || ev > top.ev)) {
      top = { key: g.game_key, ev, market: g.analytics.ev_vs_pm.best_market };
    }
  }
  const el = document.getElementById("top-ev-game");
  if (!top) {
    el.textContent = "無資料";
  } else {
    el.textContent = `${top.key} (${top.market} ${fmtSignedPct(top.ev)})`;
    el.className = top.ev > 0 ? "mono ev-pos" : "mono";
  }
}

function getFilteredAndSortedGames() {
  const onlyPosEv = document.getElementById("filter-pos-ev").checked;
  const onlyHighLiq = document.getElementById("filter-high-liq").checked;
  const hideInjRisk = document.getElementById("filter-hide-inj-risk").checked;
  const sortBy = document.getElementById("sort-select").value;

  const filtered = currentGames.filter((g) => {
    const a = g.analytics || {};
    if (onlyPosEv && !(a.ev_vs_pm?.best > 0)) return false;
    if (onlyHighLiq && a.pm_low_liquidity) return false;
    if (hideInjRisk && a.injury_risk_flag) return false;
    return true;
  });

  filtered.sort((g1, g2) => {
    const a1 = g1.analytics || {};
    const a2 = g2.analytics || {};
    if (sortBy === "ev_vs_model") {
      return (a2.ev_vs_model?.best ?? -999) - (a1.ev_vs_model?.best ?? -999);
    }
    if (sortBy === "volume") {
      return (a2.pm_total_volume ?? 0) - (a1.pm_total_volume ?? 0);
    }
    if (sortBy === "tipoff") {
      return String(g1.start_time_utc || "").localeCompare(String(g2.start_time_utc || ""));
    }
    return (a2.ev_vs_pm?.best ?? -999) - (a1.ev_vs_pm?.best ?? -999);
  });

  return filtered;
}

function divergenceBadge(flag) {
  if (flag === "PM_STEAM_AWAY" || flag === "PM_STEAM_HOME") {
    return `<span class="badge badge-green">${escHtml(flag)}</span>`;
  }
  if (flag === "LOW_LIQUIDITY") return `<span class="badge badge-yellow">LOW_LIQ</span>`;
  if (flag === "ALIGNED") return `<span class="badge badge-muted">ALIGNED</span>`;
  return `<span class="badge badge-muted">${escHtml(flag || "--")}</span>`;
}

function injuryBadgeClass(status) {
  const s = String(status || "").toLowerCase();
  if (s.includes("out") || s.includes("susp")) return "badge-red";
  if (s.includes("quest") || s.includes("doubt") || s.includes("day-to-day")) return "badge-yellow";
  return "badge-muted";
}

function renderInjuryList(teamAbbr, items) {
  if (!items || !items.length) {
    return `<div><strong>${escHtml(teamAbbr)} 傷兵</strong><div class="muted small">無傷兵回報</div></div>`;
  }
  const lis = items
    .map(
      (i) => `<li class="inj-item">
        <span>${escHtml(i.player)} <span class="muted">(${escHtml(i.position || "-")})</span></span>
        <span class="badge ${injuryBadgeClass(i.status)}">${escHtml(i.status)}</span>
      </li>`
    )
    .join("");
  return `<div><strong>${escHtml(teamAbbr)} 傷兵 (${items.length})</strong><ul class="inj-list">${lis}</ul></div>`;
}

function renderGamesTable() {
  const games = getFilteredAndSortedGames();
  document.getElementById("games-count").textContent = `${games.length} / ${currentGames.length} 場`;
  const tbody = document.getElementById("games-tbody");

  if (!games.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="empty-cell">無符合篩選條件的賽事</td></tr>`;
    return;
  }

  const rowsHtml = [];
  for (const g of games) {
    const a = g.analytics || {};
    const awayFeat = a.features?.away || {};
    const homeFeat = a.features?.home || {};
    const b2bAway = awayFeat.is_b2b ? `<span class="badge badge-yellow">B2B</span>` : "";
    const b2bHome = homeFeat.is_b2b ? `<span class="badge badge-yellow">B2B</span>` : "";
    const injRisk = a.injury_risk_flag ? `<span class="badge badge-red">INJ RISK</span>` : "";
    const liqTag = a.pm_low_liquidity
      ? `<span class="badge badge-yellow">低流動</span>`
      : `<span class="badge badge-blue">高流動</span>`;

    const evPm = a.ev_vs_pm || {};
    const evModel = a.ev_vs_model || {};
    const evPmCls = evPm.best > 0 ? "ev-pos" : "ev-neg";
    const evModCls = evModel.best > 0 ? "ev-pos" : "ev-neg";
    const isExpanded = expandedKeys.has(g.game_key);

    rowsHtml.push(`
      <tr class="game-row">
        <td>
          <div class="team-line">
            <span><strong>${escHtml(g.away.abbr)}</strong> <span class="muted">(${escHtml(g.away.record || "-")})</span> ${b2bAway}</span>
            <span class="muted">@</span>
            <span><strong>${escHtml(g.home.abbr)}</strong> <span class="muted">(${escHtml(g.home.record || "-")})</span> ${b2bHome}</span>
          </div>
          <div class="small muted mono">${fmtHkt(g.start_time_utc)} · ${escHtml(g.status_detail || g.status)} ${injRisk}</div>
        </td>
        <td class="mono">
          <div>${escHtml(g.away.abbr)} ${fmtAmerican(a.away_ml)}</div>
          <div>${escHtml(g.home.abbr)} ${fmtAmerican(a.home_ml)}</div>
          <div class="small muted">${escHtml(a.provider || "-")} (讓分 ${a.home_spread ?? "--"})</div>
        </td>
        <td class="mono">
          <div>${fmtPct(a.p_book_fair?.away)}</div>
          <div>${fmtPct(a.p_book_fair?.home)}</div>
          <div class="small muted">Vig ${fmtPct(a.p_book_fair?.vig, 2)}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(a.p_pm_fair?.away)}</div>
          <div>${fmtPct(a.p_pm_fair?.home)}</div>
          <div class="small">${liqTag} <span class="muted">${fmtUsd(a.pm_total_volume)}</span></div>
        </td>
        <td class="mono">
          <div>${fmtPct(a.p_model_win?.away)} <span class="small muted">(${fmtPct(a.p_raw_win?.away, 0)})</span></div>
          <div>${fmtPct(a.p_model_win?.home)} <span class="small muted">(${fmtPct(a.p_raw_win?.home, 0)})</span></div>
          <div class="small muted">Margin ${a.proj_margin > 0 ? "+" : ""}${a.proj_margin ?? "--"}</div>
        </td>
        <td class="mono">
          <div class="${evPmCls}">${fmtSignedPct(evPm.best)}</div>
          <div class="small muted">${escHtml(evPm.best_market || "--")}</div>
        </td>
        <td class="mono">
          <div class="${evModCls}">${fmtSignedPct(evModel.best)}</div>
          <div class="small muted">${escHtml(evModel.best_market || "--")}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(evPm.kelly_quarter, 2)}</div>
          <div class="small muted">Mod ${fmtPct(evModel.kelly_quarter, 2)}</div>
        </td>
        <td>
          <div class="actions-col">
            ${divergenceBadge(a.divergence_flag)}
            <button type="button" data-action="toggle-detail" data-key="${escHtml(g.game_key)}">${isExpanded ? "收合" : "傷兵/盤口"}</button>
            <button type="button" data-action="add-paper" data-key="${escHtml(g.game_key)}">+ 模擬</button>
          </div>
        </td>
      </tr>
    `);

    if (isExpanded) {
      const pm = g.markets?.polymarket;
      const kal = g.markets?.kalshi;
      const pmLine = pm
        ? `Polymarket: ${g.away.abbr} ${fmtPct(pm.away_prob)} / ${g.home.abbr} ${fmtPct(pm.home_prob)} (Vol ${fmtUsd(pm.volume)})`
        : "Polymarket: 無資料";
      const kalLine = kal
        ? `Kalshi: ${g.away.abbr} ${fmtPct(kal.away?.mid_price)} / ${g.home.abbr} ${fmtPct(kal.home?.mid_price)} (Vol ${fmtUsd((kal.away?.volume || 0) + (kal.home?.volume || 0))})`
        : "Kalshi: 無資料";

      rowsHtml.push(`
        <tr class="detail-row">
          <td colspan="9">
            <div class="detail-box">
              ${renderInjuryList(g.away.abbr, g.injuries?.away)}
              ${renderInjuryList(g.home.abbr, g.injuries?.home)}
              <div>
                <strong>市場明細與特徵拆解</strong>
                <div class="small mono muted" style="margin-top:6px;">${escHtml(pmLine)}</div>
                <div class="small mono muted">${escHtml(kalLine)}</div>
                <div class="small mono muted">${escHtml(g.away.abbr)} NetRtg ${awayFeat.net_rating ?? "--"} (Rest ${awayFeat.rest_days ?? "-"}d, Inj -${awayFeat.injury?.penalty_pts ?? 0})</div>
                <div class="small mono muted">${escHtml(g.home.abbr)} NetRtg ${homeFeat.net_rating ?? "--"} (Rest ${homeFeat.rest_days ?? "-"}d, Inj -${homeFeat.injury?.penalty_pts ?? 0})</div>
              </div>
            </div>
          </td>
        </tr>
      `);
    }
  }

  tbody.innerHTML = rowsHtml.join("");
}

function renderHistory(stats) {
  const badge = document.getElementById("history-sample-badge");
  const container = document.getElementById("history-content");
  const sampleSize = stats?.sample_size ?? 0;
  badge.textContent = `樣本: ${sampleSize}`;

  if (sampleSize === 0) {
    container.innerHTML = `
      <div class="kpi-grid">
        <div class="kpi-card"><div class="small muted">樣本數</div><div class="kpi-val mono">0</div></div>
        <div class="kpi-card"><div class="small muted">Brier Score</div><div class="kpi-val mono">--</div></div>
        <div class="kpi-card"><div class="small muted">Log Loss</div><div class="kpi-val mono">--</div></div>
        <div class="kpi-card"><div class="small muted">Avg CLV%</div><div class="kpi-val mono">--</div></div>
        <div class="kpi-card"><div class="small muted">模擬 ROI</div><div class="kpi-val mono">--</div></div>
      </div>
      <div class="muted">等待歷史快照完賽結算：目前無已結算場次，已自動留存今日開盤快照於 <span class="mono">data/snapshots/</span>，待賽後更新終盤與賽果即自動顯示 CLV 統計。</div>
    `;
    return;
  }

  container.innerHTML = `
    <div class="kpi-grid">
      <div class="kpi-card"><div class="small muted">樣本數</div><div class="kpi-val mono">${sampleSize}</div></div>
      <div class="kpi-card"><div class="small muted">Brier Score</div><div class="kpi-val mono">${stats.brier_score ?? "--"}</div></div>
      <div class="kpi-card"><div class="small muted">Log Loss</div><div class="kpi-val mono">${stats.log_loss ?? "--"}</div></div>
      <div class="kpi-card"><div class="small muted">Avg CLV%</div><div class="kpi-val mono">${fmtSignedPct(stats.avg_clv)}</div></div>
      <div class="kpi-card"><div class="small muted">模擬 ROI</div><div class="kpi-val mono">${fmtSignedPct(stats.roi)}</div></div>
    </div>
  `;
}

function loadPaperBets() {
  try {
    const raw = localStorage.getItem(PAPER_BETS_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function savePaperBets(bets) {
  localStorage.setItem(PAPER_BETS_KEY, JSON.stringify(bets));
}

function addPaperBetForGame(gameKey) {
  const g = currentGames.find((x) => x.game_key === gameKey);
  if (!g) return;
  const a = g.analytics || {};
  const evPm = a.ev_vs_pm || {};
  const side = evPm.best_side || "away";
  const market = evPm.best_market || "ML_AWAY";
  const odds = side === "home" ? a.home_ml : a.away_ml;
  const pmProb = side === "home" ? a.p_pm_fair?.home : a.p_pm_fair?.away;

  const bets = loadPaperBets();
  bets.unshift({
    id: `${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    game_key: g.game_key,
    market,
    odds,
    pm_prob: pmProb,
    kelly_pct: evPm.kelly_quarter ?? 0,
    status: "PENDING",
  });
  savePaperBets(bets);
  renderPaperBets();
}

function renderPaperBets() {
  const bets = loadPaperBets();
  const tbody = document.getElementById("paper-tbody");
  const summary = document.getElementById("paper-summary");

  let wins = 0;
  let settled = 0;
  for (const b of bets) {
    if (b.status === "WIN" || b.status === "LOSS") {
      settled += 1;
      if (b.status === "WIN") wins += 1;
    }
  }
  summary.textContent = settled ? `${bets.length} 筆 · 勝率 ${wins}/${settled}` : `${bets.length} 筆`;

  if (!bets.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">尚無模擬注單，請於上方賽事列點擊「+ 模擬」</td></tr>`;
    return;
  }

  tbody.innerHTML = bets
    .map(
      (b) => `
      <tr class="mono">
        <td>${escHtml(b.game_key)}</td>
        <td>${escHtml(b.market)}</td>
        <td>${fmtAmerican(b.odds)}</td>
        <td>${fmtPct(b.pm_prob)}</td>
        <td>${fmtPct(b.kelly_pct, 2)}</td>
        <td>
          <select data-action="bet-status" data-id="${escHtml(b.id)}">
            <option value="PENDING" ${b.status === "PENDING" ? "selected" : ""}>PENDING</option>
            <option value="WIN" ${b.status === "WIN" ? "selected" : ""}>WIN</option>
            <option value="LOSS" ${b.status === "LOSS" ? "selected" : ""}>LOSS</option>
            <option value="PUSH" ${b.status === "PUSH" ? "selected" : ""}>PUSH</option>
          </select>
        </td>
        <td><button type="button" data-action="del-bet" data-id="${escHtml(b.id)}">刪</button></td>
      </tr>
    `
    )
    .join("");
}

async function loadAll() {
  try {
    const [todayResp, histResp] = await Promise.all([
      fetch("./data/today.json", { cache: "no-store" }),
      fetch("./data/history_stats.json", { cache: "no-store" }),
    ]);
    if (!todayResp.ok) throw new Error(`today.json HTTP ${todayResp.status}`);
    const today = await todayResp.json();
    currentGames = today.games || [];
    renderTopSummary(today);
    renderGamesTable();

    if (histResp.ok) {
      const hist = await histResp.json();
      renderHistory(hist);
    } else {
      renderHistory({ sample_size: 0 });
    }
  } catch (err) {
    document.getElementById("games-tbody").innerHTML =
      `<tr><td colspan="9" class="empty-cell">讀取失敗：${escHtml(err.message)}</td></tr>`;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  ["filter-pos-ev", "filter-high-liq", "filter-hide-inj-risk", "sort-select"].forEach((id) => {
    document.getElementById(id).addEventListener("change", renderGamesTable);
  });
  document.getElementById("btn-refresh").addEventListener("click", loadAll);

  document.getElementById("games-tbody").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const key = btn.dataset.key;
    if (action === "toggle-detail") {
      if (expandedKeys.has(key)) expandedKeys.delete(key);
      else expandedKeys.add(key);
      renderGamesTable();
    } else if (action === "add-paper") {
      addPaperBetForGame(key);
    }
  });

  document.getElementById("paper-tbody").addEventListener("change", (e) => {
    const sel = e.target.closest("select[data-action='bet-status']");
    if (!sel) return;
    const bets = loadPaperBets().map((b) => (b.id === sel.dataset.id ? { ...b, status: sel.value } : b));
    savePaperBets(bets);
    renderPaperBets();
  });

  document.getElementById("paper-tbody").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action='del-bet']");
    if (!btn) return;
    const bets = loadPaperBets().filter((b) => b.id !== btn.dataset.id);
    savePaperBets(bets);
    renderPaperBets();
  });

  document.getElementById("btn-clear-bets").addEventListener("click", () => {
    localStorage.removeItem(PAPER_BETS_KEY);
    renderPaperBets();
  });

  renderPaperBets();
  loadAll();
});
