"use strict";

const PAPER_BETS_KEY = "nba_ev_paper_bets_v1";
let currentGames = [];
let expandedKeys = new Set();
let activeMarketTab = "ML";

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

function fmtSignedNum(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(digits)}`;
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
    const a = g.analytics || {};
    const candidates = [
      { ev: a.ev_vs_pm?.best, market: a.ev_vs_pm?.best_market },
      { ev: a.spread_analytics?.ev_spread_vs_pm?.best, market: a.spread_analytics?.ev_spread_vs_pm?.best_side },
    ];
    for (const c of candidates) {
      if (c.ev !== null && c.ev !== undefined && (top === null || c.ev > top.ev)) {
        top = { key: g.game_key, ev: c.ev, market: c.market };
      }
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

function getActiveTabEv(game) {
  const a = game.analytics || {};
  if (activeMarketTab === "SPREAD") {
    return a.spread_analytics?.ev_spread_vs_pm?.best ?? a.spread_analytics?.ev_spread_vs_model?.best ?? -999;
  }
  if (activeMarketTab === "TOTAL") {
    return a.total_analytics?.ev_total_vs_model?.best ?? -999;
  }
  return a.ev_vs_pm?.best ?? -999;
}

function getFilteredAndSortedGames() {
  const onlyPosEv = document.getElementById("filter-pos-ev").checked;
  const onlyHighLiq = document.getElementById("filter-high-liq").checked;
  const hideInjRisk = document.getElementById("filter-hide-inj-risk").checked;
  const sortBy = document.getElementById("sort-select").value;

  const filtered = currentGames.filter((g) => {
    const a = g.analytics || {};
    if (onlyPosEv && !(getActiveTabEv(g) > 0)) return false;
    if (onlyHighLiq && a.pm_low_liquidity) return false;
    if (hideInjRisk && a.injury_risk_flag) return false;
    return true;
  });

  filtered.sort((g1, g2) => {
    const a1 = g1.analytics || {};
    const a2 = g2.analytics || {};
    if (sortBy === "ev_vs_model") {
      const m1 = activeMarketTab === "SPREAD"
        ? (a1.spread_analytics?.ev_spread_vs_model?.best ?? -999)
        : activeMarketTab === "TOTAL"
          ? (a1.total_analytics?.ev_total_vs_model?.best ?? -999)
          : (a1.ev_vs_model?.best ?? -999);
      const m2 = activeMarketTab === "SPREAD"
        ? (a2.spread_analytics?.ev_spread_vs_model?.best ?? -999)
        : activeMarketTab === "TOTAL"
          ? (a2.total_analytics?.ev_total_vs_model?.best ?? -999)
          : (a2.ev_vs_model?.best ?? -999);
      return m2 - m1;
    }
    if (sortBy === "volume") {
      return (a2.pm_total_volume ?? 0) - (a1.pm_total_volume ?? 0);
    }
    if (sortBy === "tipoff") {
      return String(g1.start_time_utc || "").localeCompare(String(g2.start_time_utc || ""));
    }
    return getActiveTabEv(g2) - getActiveTabEv(g1);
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

function steamBadge(steamFlag) {
  if (!steamFlag || steamFlag === "STEADY") return "";
  return `<span class="badge badge-green">STEAM: ${escHtml(steamFlag.replace("_STEAM", ""))}</span>`;
}

function movementLabel(mv, tab) {
  if (!mv || !mv.open || !mv.current) return "--";
  if (tab === "SPREAD") {
    const o = mv.open.home_spread;
    const c = mv.current.home_spread;
    const d = mv.delta?.home_spread ?? 0;
    if (o === null || c === null || o === undefined || c === undefined) return "--";
    return `主讓 ${fmtSignedNum(o)} → ${fmtSignedNum(c)} (${fmtSignedNum(d)})`;
  }
  if (tab === "TOTAL") {
    const o = mv.open.over_under;
    const c = mv.current.over_under;
    const d = mv.delta?.over_under ?? 0;
    if (o === null || c === null || o === undefined || c === undefined) return "--";
    return `總分 ${o} → ${c} (${fmtSignedNum(d)})`;
  }
  const o = mv.open.pm_away ?? mv.open.book_away;
  const c = mv.current.pm_away ?? mv.current.book_away;
  const d = mv.open.pm_away !== null ? (mv.delta?.pm_away ?? 0) : (mv.delta?.book_away ?? 0);
  return `客勝 ${fmtPct(o, 1)} → ${fmtPct(c, 1)} (${fmtSignedPct(d, 1)})`;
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

function renderSvgChart(history, key, title, formatFn, color) {
  const pts = (history || []).filter((p) => p[key] !== null && p[key] !== undefined);
  if (pts.length < 2) {
    return `<div class="svg-chart-wrap"><div class="small muted">${escHtml(title)}：累積快照中（${pts.length}/2 筆）</div></div>`;
  }
  const W = 320;
  const H = 84;
  const padX = 10;
  const padY = 14;
  const vals = pts.map((p) => Number(p[key]));
  let minV = Math.min(...vals);
  let maxV = Math.max(...vals);
  if (maxV - minV < 1e-6) {
    minV -= 0.5;
    maxV += 0.5;
  }
  const coords = pts.map((p, idx) => {
    const x = padX + (idx / (pts.length - 1)) * (W - 2 * padX);
    const y = H - padY - ((Number(p[key]) - minV) / (maxV - minV)) * (H - 2 * padY);
    return { x: Number(x.toFixed(1)), y: Number(y.toFixed(1)), val: Number(p[key]), ts: p.ts };
  });
  const polyPoints = coords.map((c) => `${c.x},${c.y}`).join(" ");
  const circles = coords
    .map((c) => `<circle cx="${c.x}" cy="${c.y}" r="2.5" fill="${color}" />`)
    .join("");
  const first = coords[0];
  const last = coords[coords.length - 1];
  return `
    <div class="svg-chart-wrap">
      <div class="team-line small">
        <span class="muted">${escHtml(title)}</span>
        <span class="mono">${escHtml(formatFn(first.val))} → ${escHtml(formatFn(last.val))}</span>
      </div>
      <svg class="svg-chart" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">
        <line x1="${padX}" y1="${H - padY}" x2="${W - padX}" y2="${H - padY}" stroke="#232c3f" stroke-width="1" />
        <polyline fill="none" stroke="${color}" stroke-width="2" points="${polyPoints}" />
        ${circles}
        <text x="${padX}" y="11" fill="#8b98b0" font-size="9" font-family="monospace">${escHtml(fmtHkt(first.ts))}</text>
        <text x="${W - padX}" y="11" fill="#8b98b0" font-size="9" font-family="monospace" text-anchor="end">${escHtml(fmtHkt(last.ts))}</text>
      </svg>
    </div>
  `;
}

function renderTableHead() {
  const thead = document.getElementById("games-thead");
  if (activeMarketTab === "SPREAD") {
    thead.innerHTML = `
      <tr>
        <th>對戰 / 開賽 (HKT) / 變盤</th>
        <th>讓分線 &amp; 賠率</th>
        <th>莊家去水<br />Spread Fair</th>
        <th>PM 反推公平讓分<br />PM Prob</th>
        <th>模型過盤率<br />Model (Margin)</th>
        <th>EV vs PM</th>
        <th>EV vs Model</th>
        <th>1/4 Kelly</th>
        <th>訊號 / 操作</th>
      </tr>`;
  } else if (activeMarketTab === "TOTAL") {
    thead.innerHTML = `
      <tr>
        <th>對戰 / 開賽 (HKT) / 變盤</th>
        <th>大小分 &amp; 賠率</th>
        <th>莊家去水<br />Total Fair</th>
        <th>市場總分基準<br />Line</th>
        <th>模型總分過盤率<br />Model (Proj Total)</th>
        <th>Push 走水率</th>
        <th>EV vs Model</th>
        <th>1/4 Kelly</th>
        <th>訊號 / 操作</th>
      </tr>`;
  } else {
    thead.innerHTML = `
      <tr>
        <th>對戰 / 開賽 (HKT) / 變盤</th>
        <th>莊家賠率 (ML)</th>
        <th>莊家去水<br />Book Fair</th>
        <th>預測市場融合<br />PM Fair</th>
        <th>模型勝率<br />Model (Raw)</th>
        <th>EV vs PM</th>
        <th>EV vs Model</th>
        <th>1/4 Kelly</th>
        <th>訊號 / 操作</th>
      </tr>`;
  }
}

function renderGamesTable() {
  renderTableHead();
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
    const mv = a.movement || {};
    const moveText = movementLabel(mv, activeMarketTab);
    const sBadge = steamBadge(mv.steam_flag);
    const isExpanded = expandedKeys.has(g.game_key);

    let cellsHtml = "";
    if (activeMarketTab === "SPREAD") {
      const sa = a.spread_analytics || {};
      const evPm = sa.ev_spread_vs_pm || {};
      const evMod = sa.ev_spread_vs_model || {};
      const awayLine = sa.home_spread !== null && sa.home_spread !== undefined ? fmtSignedNum(-sa.home_spread) : "--";
      const homeLine = sa.home_spread !== null && sa.home_spread !== undefined ? fmtSignedNum(sa.home_spread) : "--";
      const pushPct = sa.model_probs?.push ? fmtPct(sa.model_probs.push, 1) : "0.0%";
      cellsHtml = `
        <td class="mono">
          <div>${escHtml(g.away.abbr)} ${awayLine} (${fmtAmerican(sa.away_spread_odds)})</div>
          <div>${escHtml(g.home.abbr)} ${homeLine} (${fmtAmerican(sa.home_spread_odds)})</div>
          <div class="small muted">Push ${pushPct}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(sa.p_book_fair?.away)}</div>
          <div>${fmtPct(sa.p_book_fair?.home)}</div>
          <div class="small muted">Vig ${fmtPct(sa.p_book_fair?.vig, 2)}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(sa.pm_probs?.away_win)}</div>
          <div>${fmtPct(sa.pm_probs?.home_win)}</div>
          <div class="small muted">PM公平主讓 ${fmtSignedNum(sa.pm_fair_home_spread)}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(sa.model_probs?.away_win)}</div>
          <div>${fmtPct(sa.model_probs?.home_win)}</div>
          <div class="small muted">Margin ${fmtSignedNum(a.proj_margin)}</div>
        </td>
        <td class="mono">
          <div class="${evPm.best > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(evPm.best)}</div>
          <div class="small muted">${escHtml(evPm.best_side || "--")}</div>
        </td>
        <td class="mono">
          <div class="${evMod.best > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(evMod.best)}</div>
          <div class="small muted">${escHtml(evMod.best_side || "--")}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(evPm.kelly_quarter, 2)}</div>
          <div class="small muted">Mod ${fmtPct(evMod.kelly_quarter, 2)}</div>
        </td>`;
    } else if (activeMarketTab === "TOTAL") {
      const ta = a.total_analytics || {};
      const evMod = ta.ev_total_vs_model || {};
      const pushPct = ta.model_probs?.push ? fmtPct(ta.model_probs.push, 1) : "0.0%";
      cellsHtml = `
        <td class="mono">
          <div>Over ${ta.over_under ?? "--"} (${fmtAmerican(ta.over_odds)})</div>
          <div>Under ${ta.over_under ?? "--"} (${fmtAmerican(ta.under_odds)})</div>
          <div class="small muted">${escHtml(a.provider || "-")}</div>
        </td>
        <td class="mono">
          <div>O ${fmtPct(ta.p_book_fair?.over)}</div>
          <div>U ${fmtPct(ta.p_book_fair?.under)}</div>
          <div class="small muted">Vig ${fmtPct(ta.p_book_fair?.vig, 2)}</div>
        </td>
        <td class="mono">
          <div>Line ${ta.over_under ?? "--"}</div>
          <div class="small muted">Raw ${a.raw_proj_total ?? "--"}</div>
        </td>
        <td class="mono">
          <div>O ${fmtPct(ta.model_probs?.over_win)}</div>
          <div>U ${fmtPct(ta.model_probs?.under_win)}</div>
          <div class="small muted">Proj ${a.proj_total ?? "--"}</div>
        </td>
        <td class="mono">
          <div>${pushPct}</div>
          <div class="small muted">${ta.model_probs?.is_integer_line ? "整數盤" : "半點盤"}</div>
        </td>
        <td class="mono">
          <div class="${evMod.best > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(evMod.best)}</div>
          <div class="small muted">${escHtml(evMod.best_side || "--")}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(evMod.kelly_quarter, 2)}</div>
          <div class="small muted">1/4 Kelly</div>
        </td>`;
    } else {
      const evPm = a.ev_vs_pm || {};
      const evModel = a.ev_vs_model || {};
      cellsHtml = `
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
          <div class="small muted">Margin ${fmtSignedNum(a.proj_margin)}</div>
        </td>
        <td class="mono">
          <div class="${evPm.best > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(evPm.best)}</div>
          <div class="small muted">${escHtml(evPm.best_market || "--")}</div>
        </td>
        <td class="mono">
          <div class="${evModel.best > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(evModel.best)}</div>
          <div class="small muted">${escHtml(evModel.best_market || "--")}</div>
        </td>
        <td class="mono">
          <div>${fmtPct(evPm.kelly_quarter, 2)}</div>
          <div class="small muted">Mod ${fmtPct(evModel.kelly_quarter, 2)}</div>
        </td>`;
    }

    rowsHtml.push(`
      <tr class="game-row">
        <td>
          <div class="team-line">
            <span><strong>${escHtml(g.away.abbr)}</strong> <span class="muted">(${escHtml(g.away.record || "-")})</span> ${b2bAway}</span>
            <span class="muted">@</span>
            <span><strong>${escHtml(g.home.abbr)}</strong> <span class="muted">(${escHtml(g.home.record || "-")})</span> ${b2bHome}</span>
          </div>
          <div class="small muted mono">${fmtHkt(g.start_time_utc)} · ${escHtml(g.status_detail || g.status)} ${injRisk}</div>
          <div class="small mono muted">${escHtml(moveText)} ${sBadge}</div>
        </td>
        ${cellsHtml}
        <td>
          <div class="actions-col">
            ${divergenceBadge(a.divergence_flag)}
            <button type="button" data-action="toggle-detail" data-key="${escHtml(g.game_key)}">${isExpanded ? "收合" : "傷兵/走勢"}</button>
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

      const probChart = renderSvgChart(
        a.line_history,
        "pm_away",
        `${g.away.abbr} 預測市場勝率走勢`,
        (v) => fmtPct(v, 1),
        "#38bdf8"
      );
      const lineChart = activeMarketTab === "TOTAL"
        ? renderSvgChart(a.line_history, "over_under", "大小分盤口線走勢", (v) => `${v}`, "#22c55e")
        : renderSvgChart(a.line_history, "home_spread", `${g.home.abbr} 讓分盤口走勢`, (v) => fmtSignedNum(v), "#eab308");

      rowsHtml.push(`
        <tr class="detail-row">
          <td colspan="9">
            <div class="detail-box">
              ${renderInjuryList(g.away.abbr, g.injuries?.away)}
              ${renderInjuryList(g.home.abbr, g.injuries?.home)}
              <div>
                <strong>盤口變動與市場明細</strong>
                <div class="small mono muted" style="margin-top:6px;">${escHtml(pmLine)}</div>
                <div class="small mono muted">${escHtml(kalLine)}</div>
                <div class="small mono muted">${escHtml(g.away.abbr)} NetRtg ${awayFeat.net_rating ?? "--"} (Off ${awayFeat.avg_pts_for ?? "--"}, Rest ${awayFeat.rest_days ?? "-"}d)</div>
                <div class="small mono muted">${escHtml(g.home.abbr)} NetRtg ${homeFeat.net_rating ?? "--"} (Off ${homeFeat.avg_pts_for ?? "--"}, Rest ${homeFeat.rest_days ?? "-"}d)</div>
                ${probChart}
                ${lineChart}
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

  let market = "ML_AWAY";
  let odds = a.away_ml;
  let refProb = a.p_pm_fair?.away;
  let kelly = a.ev_vs_pm?.kelly_quarter ?? 0;

  if (activeMarketTab === "SPREAD") {
    const sa = a.spread_analytics || {};
    const ev = sa.ev_spread_vs_pm || {};
    const isHome = ev.best_side === "SPREAD_HOME";
    market = ev.best_side || "SPREAD_AWAY";
    odds = isHome ? sa.home_spread_odds : sa.away_spread_odds;
    refProb = isHome ? sa.pm_probs?.home_win : sa.pm_probs?.away_win;
    kelly = ev.kelly_quarter ?? 0;
  } else if (activeMarketTab === "TOTAL") {
    const ta = a.total_analytics || {};
    const ev = ta.ev_total_vs_model || {};
    const isUnder = ev.best_side === "TOTAL_UNDER";
    market = ev.best_side || "TOTAL_OVER";
    odds = isUnder ? ta.under_odds : ta.over_odds;
    refProb = isUnder ? ta.model_probs?.under_win : ta.model_probs?.over_win;
    kelly = ev.kelly_quarter ?? 0;
  } else {
    const evPm = a.ev_vs_pm || {};
    const isHome = evPm.best_side === "home";
    market = evPm.best_market || "ML_AWAY";
    odds = isHome ? a.home_ml : a.away_ml;
    refProb = isHome ? a.p_pm_fair?.home : a.p_pm_fair?.away;
    kelly = evPm.kelly_quarter ?? 0;
  }

  const bets = loadPaperBets();
  bets.unshift({
    id: `${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
    game_key: g.game_key,
    market,
    odds,
    pm_prob: refProb,
    kelly_pct: kelly,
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

  document.getElementById("market-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-tab]");
    if (!btn) return;
    activeMarketTab = btn.dataset.tab;
    document.querySelectorAll("#market-tabs .tab-btn").forEach((el) => {
      el.classList.toggle("active", el.dataset.tab === activeMarketTab);
    });
    renderGamesTable();
  });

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
