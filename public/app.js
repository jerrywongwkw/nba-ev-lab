"use strict";

const PAPER_BETS_KEY = "nba_ev_paper_bets_v1";
let todayData = null;
let historyData = null;
let activeView = "COMBOS"; // COMBOS | SPREAD | TOTAL | ALL
let expandedKeys = new Set();

function fmtPct(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  return `${(Number(val) * 100).toFixed(digits)}%`;
}

function fmtSignedPct(val, digits = 2) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const num = Number(val) * 100;
  return `${num > 0 ? "+" : ""}${num.toFixed(digits)}%`;
}

function fmtSignedNum(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
  const n = Number(val);
  const s = n % 1 === 0 ? n.toFixed(0) : n.toFixed(digits);
  return `${n > 0 ? "+" : ""}${s}`;
}

function fmtAmerican(val) {
  if (val === null || val === undefined) return "--";
  const n = Number(val);
  return n > 0 ? `+${n}` : `${n}`;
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

function comboTypeLabel(t) {
  if (t === "SINGLE_SPREAD") return "單場讓分";
  if (t === "SINGLE_TOTAL") return "單場大小分";
  if (t === "PARLAY_2") return "2串1";
  if (t === "PARLAY_3") return "3串1";
  return t || "組合";
}

function renderSourceLights(sources) {
  const container = document.getElementById("source-lights");
  const entries = [
    ["ESPN", sources?.espn],
    ["Polymarket", sources?.polymarket],
    ["Kalshi", sources?.kalshi],
    ["Yahoo", sources?.odds_scraper],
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

function renderTopStatus() {
  if (!todayData) return;
  const games = todayData.games || [];
  const rc = todayData.recommended_combos || {};
  const scheduled = games.filter((g) => String(g.status || "").toUpperCase().includes("SCHEDULED")).length;
  const singlesCnt = (rc.singles_spread?.length || 0) + (rc.singles_total?.length || 0);
  const parlaysCnt = (rc.parlays_2?.length || 0) + (rc.parlays_3?.length || 0);
  const postCalN = historyData?.post_calibration?.sample_size ?? rc.meta?.post_calibration_sample_size ?? 0;

  document.getElementById("updated-hkt").textContent = fmtHkt(todayData.generated_at_utc);
  document.getElementById("scheduled-count").textContent = `${scheduled} / ${games.length} 場`;
  document.getElementById("combo-summary-count").textContent = `${singlesCnt} 單場 / ${parlaysCnt} 串關`;
  document.getElementById("post-cal-count").textContent = `${postCalN} 場`;
  if (rc.meta?.small_sample_notice) {
    document.getElementById("notice-banner").textContent = rc.meta.small_sample_notice;
  }
  renderSourceLights(todayData.meta?.sources);
}

function renderComboCard(item, rankIdx) {
  const legs = item.legs || [];
  const isParlay = legs.length >= 2;
  const isHighlight = item.ev_qualified && (item.dual_track_positive || item.dual_track_count > 0 || rankIdx === 0);

  const tags = [
    `<span class="badge badge-blue">${escHtml(comboTypeLabel(item.combo_type))}</span>`,
  ];
  if (isParlay) tags.push(`<span class="badge badge-muted">跨場獨立</span>`);
  if (item.has_integer_line) tags.push(`<span class="badge badge-yellow">含走水線</span>`);
  if (item.dual_track_positive || item.dual_track_count > 0) {
    tags.push(`<span class="badge badge-red">雙軌正EV</span>`);
  }
  if (!item.ev_qualified) {
    tags.push(`<span class="badge badge-muted">觀察名單</span>`);
  }

  const legsHtml = legs
    .map((leg) => {
      const openTxt = leg.open_line !== null && leg.open_line !== undefined
        ? (leg.market_type === "SPREAD"
            ? `${fmtSignedNum(leg.open_line)}→${fmtSignedNum(leg.line)}`
            : `${leg.open_line}→${leg.line}`)
        : `${leg.line}`;
      const steamTag = leg.steam_flag && leg.steam_flag !== "STEADY"
        ? `<span class="badge badge-green">STEAM</span>`
        : "";
      const dualTrackTxt = leg.ev_vs_pm !== null && leg.ev_vs_pm !== undefined
        ? `PM ${fmtSignedPct(leg.ev_vs_pm, 1)} / Mod ${fmtSignedPct(leg.ev_vs_model, 1)}`
        : `Mod ${fmtSignedPct(leg.ev_vs_model, 1)}`;
      return `
        <div class="leg-row">
          <div>
            <div class="leg-main">${escHtml(leg.matchup)} · <span>${escHtml(leg.pick_label)}</span></div>
            <div class="small muted mono">初→現 ${escHtml(openTxt)} · ${escHtml(dualTrackTxt)} ${steamTag}</div>
          </div>
          <div class="mono small"><strong>${leg.decimal_odds.toFixed(2)}</strong> (${fmtAmerican(leg.american_odds)})</div>
        </div>
      `;
    })
    .join("");

  const evCls = item.ev_combo > 0 ? "ev-pos" : "ev-neg";
  const stakeLabel = isParlay ? "1/8 Kelly" : "1/4 Kelly";
  const payloadEnc = escHtml(JSON.stringify({
    label: legs.map((l) => `${l.matchup.split(" @ ")[0]}/${l.pick_label}`).join(" + "),
    odds: item.decimal_odds,
    ev: item.ev_combo,
    stake: item.kelly_stake,
  }));

  return `
    <article class="combo-card ${isHighlight ? "highlight" : ""}">
      <div class="combo-card-head">
        <div class="combo-tags">${tags.join("")}</div>
        <button type="button" class="btn-add-paper" data-action="add-combo-paper" data-payload="${payloadEnc}">+ 模擬</button>
      </div>
      <div class="combo-legs">${legsHtml}</div>
      <div class="combo-metrics mono">
        <div class="metric-pair">
          <span class="muted">合成賠率</span>
          <strong>${Number(item.decimal_odds).toFixed(2)}x</strong>
        </div>
        <div class="metric-pair">
          <span class="muted">組合淨 EV</span>
          <strong class="${evCls}">${fmtSignedPct(item.ev_combo, 2)}</strong>
        </div>
        <div class="metric-pair">
          <span class="muted">保守模擬 (${stakeLabel})</span>
          <strong>${fmtPct(item.kelly_stake, 2)}</strong>
        </div>
      </div>
    </article>
  `;
}

function renderCombosSection() {
  const section = document.getElementById("combos-section");
  const titleEl = document.getElementById("combos-title");
  const bodyEl = document.getElementById("combos-body");

  if (activeView === "ALL") {
    section.classList.add("hidden");
    return;
  }
  section.classList.remove("hidden");

  const rc = todayData?.recommended_combos || {};
  let cards = [];
  if (activeView === "SPREAD") {
    titleEl.textContent = "讓分精選（Top 3 單場正 EV）";
    cards = rc.singles_spread || [];
  } else if (activeView === "TOTAL") {
    titleEl.textContent = "大小分精選（Top 3 單場正 EV）";
    cards = rc.singles_total || [];
  } else {
    titleEl.textContent = "推薦組合看板（跨場獨立・讓分／大小分）";
    cards = [
      ...(rc.parlays_2 || []),
      ...(rc.parlays_3 || []),
      ...(rc.singles_spread || []),
      ...(rc.singles_total || []),
    ];
  }

  if (!cards.length) {
    const wl = rc.watchlist || [];
    const wlFiltered = activeView === "SPREAD"
      ? wl.filter((w) => w.combo_type === "SINGLE_SPREAD")
      : activeView === "TOTAL"
        ? wl.filter((w) => w.combo_type === "SINGLE_TOTAL")
        : wl;
    const wlHtml = wlFiltered.length
      ? `<details class="watchlist-fold">
           <summary>展開最接近門檻的觀察名單（${wlFiltered.length} 筆・未達正 EV）</summary>
           <div class="combo-grid" style="margin-top:10px;">${wlFiltered.map((w, i) => renderComboCard(w, i + 1)).join("")}</div>
         </details>`
      : "";
    bodyEl.innerHTML = `
      <div class="empty-state">今日暫無達標正 EV 讓分／大小分組合，建議觀望</div>
      ${wlHtml}
    `;
    return;
  }

  bodyEl.innerHTML = `<div class="combo-grid">${cards.map((c, idx) => renderComboCard(c, idx)).join("")}</div>`;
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
  const W = 300;
  const H = 76;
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
  const poly = coords.map((c) => `${c.x},${c.y}`).join(" ");
  const dots = coords.map((c) => `<circle cx="${c.x}" cy="${c.y}" r="2.5" fill="${color}" />`).join("");
  const first = coords[0];
  const last = coords[coords.length - 1];
  return `
    <div class="svg-chart-wrap">
      <div class="line-box-head small">
        <span class="muted">${escHtml(title)}</span>
        <span class="mono">${escHtml(formatFn(first.val))} → ${escHtml(formatFn(last.val))}</span>
      </div>
      <svg class="svg-chart" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">
        <line x1="${padX}" y1="${H - padY}" x2="${W - padX}" y2="${H - padY}" stroke="#2a354b" stroke-width="1" />
        <polyline fill="none" stroke="${color}" stroke-width="2" points="${poly}" />
        ${dots}
        <text x="${padX}" y="10" fill="#94a3b8" font-size="9" font-family="monospace">${escHtml(fmtHkt(first.ts))}</text>
        <text x="${W - padX}" y="10" fill="#94a3b8" font-size="9" font-family="monospace" text-anchor="end">${escHtml(fmtHkt(last.ts))}</text>
      </svg>
    </div>
  `;
}

function getBestSpreadOrTotalEv(g) {
  const a = g.analytics || {};
  const sa = a.spread_analytics || {};
  const ta = a.total_analytics || {};
  const vals = [
    sa.ev_spread_vs_pm?.best,
    sa.ev_spread_vs_model?.best,
    ta.ev_total_vs_model?.best,
  ].filter((v) => v !== null && v !== undefined);
  return vals.length ? Math.max(...vals) : -999;
}

function renderGamesList() {
  const listEl = document.getElementById("games-list");
  const allGames = todayData?.games || [];
  const onlyPosEv = document.getElementById("filter-pos-ev").checked;
  const onlyHighLiq = document.getElementById("filter-high-liq").checked;
  const hideInjRisk = document.getElementById("filter-hide-inj-risk").checked;

  const filtered = allGames.filter((g) => {
    const a = g.analytics || {};
    if (onlyPosEv && !(getBestSpreadOrTotalEv(g) > 0)) return false;
    if (onlyHighLiq && a.pm_low_liquidity) return false;
    if (hideInjRisk && a.injury_risk_flag) return false;
    return true;
  });

  filtered.sort((g1, g2) => {
    if (activeView === "TOTAL") {
      return (g2.analytics?.total_analytics?.ev_total_vs_model?.best ?? -999)
        - (g1.analytics?.total_analytics?.ev_total_vs_model?.best ?? -999);
    }
    return getBestSpreadOrTotalEv(g2) - getBestSpreadOrTotalEv(g1);
  });

  document.getElementById("games-count").textContent = `${filtered.length} / ${allGames.length} 場`;
  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state">無符合篩選條件的賽事</div>`;
    return;
  }

  listEl.innerHTML = filtered
    .map((g) => {
      const a = g.analytics || {};
      const sa = a.spread_analytics || {};
      const ta = a.total_analytics || {};
      const mv = a.movement || {};
      const isExp = expandedKeys.has(g.game_key);

      const b2bAway = a.features?.away?.is_b2b ? `<span class="badge badge-yellow">客B2B</span>` : "";
      const b2bHome = a.features?.home?.is_b2b ? `<span class="badge badge-yellow">主B2B</span>` : "";
      const injBadge = a.injury_risk_flag ? `<span class="badge badge-red">傷兵高風險</span>` : "";
      const steamBadge = mv.steam_flag && mv.steam_flag !== "STEADY"
        ? `<span class="badge badge-green">${escHtml(mv.steam_flag)}</span>`
        : "";

      const hs = sa.home_spread;
      const openHs = mv.open?.home_spread;
      const spreadMoveTxt = hs !== null && hs !== undefined
        ? (openHs !== null && openHs !== undefined && openHs !== hs
            ? `初 ${fmtSignedNum(openHs)} → 現 ${fmtSignedNum(hs)}`
            : `主讓 ${fmtSignedNum(hs)}`)
        : "--";
      const spEvPm = sa.ev_spread_vs_pm?.best;
      const spEvMod = sa.ev_spread_vs_model?.best;

      const ou = ta.over_under;
      const openOu = mv.open?.over_under;
      const totalMoveTxt = ou !== null && ou !== undefined
        ? (openOu !== null && openOu !== undefined && openOu !== ou
            ? `初 ${openOu} → 現 ${ou}`
            : `總分 ${ou}`)
        : "--";
      const totEvMod = ta.ev_total_vs_model?.best;

      let detailHtml = "";
      if (isExp) {
        const mlEvPm = a.ev_vs_pm || {};
        const mlEvMod = a.ev_vs_model || {};
        detailHtml = `
          <div class="detail-panel">
            <div>
              <strong>獨贏 (ML) 與三方勝率</strong>
              <div class="mono small muted" style="margin-top:6px;">
                <div>賠率：${escHtml(g.away.abbr)} ${fmtAmerican(a.away_ml)} / ${escHtml(g.home.abbr)} ${fmtAmerican(a.home_ml)} (${escHtml(a.provider || "-")})</div>
                <div>莊家去水：${fmtPct(a.p_book_fair?.away)} / ${fmtPct(a.p_book_fair?.home)} (Vig ${fmtPct(a.p_book_fair?.vig, 2)})</div>
                <div>預測市場：${fmtPct(a.p_pm_fair?.away)} / ${fmtPct(a.p_pm_fair?.home)} (${a.pm_low_liquidity ? "低流動" : "高流動"})</div>
                <div>校準模型：${fmtPct(a.p_model_win?.away)} / ${fmtPct(a.p_model_win?.home)} (Margin ${fmtSignedNum(a.proj_margin)})</div>
                <div>ML EV：PM ${fmtSignedPct(mlEvPm.best)} (${escHtml(mlEvPm.best_market || "-")}) · Mod ${fmtSignedPct(mlEvMod.best)}</div>
              </div>
            </div>
            <div>
              ${renderInjuryList(g.away.abbr, g.injuries?.away)}
              <div style="margin-top:8px;">${renderInjuryList(g.home.abbr, g.injuries?.home)}</div>
            </div>
            <div>
              <strong>盤口變盤折線圖 (SVG)</strong>
              ${renderSvgChart(a.line_history, "home_spread", `${g.home.abbr} 主讓分走勢`, (v) => fmtSignedNum(v), "#eab308")}
              ${renderSvgChart(a.line_history, "over_under", "大小分盤口走勢", (v) => `${v}`, "#22c55e")}
            </div>
          </div>
        `;
      }

      return `
        <div class="game-item">
          <div class="game-top">
            <div class="game-matchup">
              <span>${escHtml(g.away.abbr)} <span class="muted small">(${escHtml(g.away.record || "-")})</span> @ ${escHtml(g.home.abbr)} <span class="muted small">(${escHtml(g.home.record || "-")})</span></span>
              ${b2bAway}${b2bHome}${injBadge}${steamBadge}
            </div>
            <div class="header-controls">
              <span class="mono small muted">${fmtHkt(g.start_time_utc)} · ${escHtml(g.status_detail || g.status)}</span>
              <button type="button" data-action="toggle-detail" data-key="${escHtml(g.game_key)}">${isExp ? "收合詳情" : "展開獨贏／傷兵／走勢"}</button>
            </div>
          </div>

          <div class="game-lines-grid mono small">
            <div class="line-box">
              <div class="line-box-head">
                <strong>讓分 (Spread)</strong>
                <span class="muted">${escHtml(spreadMoveTxt)}</span>
              </div>
              <div>${escHtml(g.away.abbr)} ${hs !== null && hs !== undefined ? fmtSignedNum(-hs) : "--"} (${fmtAmerican(sa.away_spread_odds)}) · ${escHtml(g.home.abbr)} ${hs !== null && hs !== undefined ? fmtSignedNum(hs) : "--"} (${fmtAmerican(sa.home_spread_odds)})</div>
              <div>
                PM EV <span class="${spEvPm > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(spEvPm)}</span> (${escHtml(sa.ev_spread_vs_pm?.best_side || "-")}) ·
                Mod EV <span class="${spEvMod > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(spEvMod)}</span>
              </div>
            </div>

            <div class="line-box">
              <div class="line-box-head">
                <strong>大小分 (O/U)</strong>
                <span class="muted">${escHtml(totalMoveTxt)} (Proj ${a.proj_total ?? "--"})</span>
              </div>
              <div>Over ${ou ?? "--"} (${fmtAmerican(ta.over_odds)}) · Under ${ou ?? "--"} (${fmtAmerican(ta.under_odds)})</div>
              <div>
                模型過盤 O ${fmtPct(ta.model_probs?.over_win)} / U ${fmtPct(ta.model_probs?.under_win)} ·
                Mod EV <span class="${totEvMod > 0 ? "ev-pos" : "ev-neg"}">${fmtSignedPct(totEvMod)}</span> (${escHtml(ta.ev_total_vs_model?.best_side || "-")})
              </div>
            </div>
          </div>
          ${detailHtml}
        </div>
      `;
    })
    .join("");
}

function renderHistory(stats) {
  const badge = document.getElementById("history-sample-badge");
  const container = document.getElementById("history-content");
  const post = stats?.post_calibration || {};
  const all = stats?.all_time || {};
  const useBlock = (post.sample_size || 0) > 0 ? post : all;
  const label = (post.sample_size || 0) > 0 ? `post_calibration (≥ ${stats.calibration_start_date})` : "all_time";
  badge.textContent = `校準後 ${post.sample_size || 0} 場 / 全期 ${all.sample_size || 0} 場`;

  if (!useBlock.sample_size) {
    container.innerHTML = `<div class="muted">等待歷史快照完賽結算，目前無已結算場次。</div>`;
    return;
  }

  const ml = useBlock.ml || {};
  const sp = useBlock.spread || {};
  const tot = useBlock.total || {};
  container.innerHTML = `
    <div class="small muted" style="margin-bottom:8px;">顯示範圍：${escHtml(label)} · 有效 CLV 樣本 ${useBlock.clv_sample_size ?? 0} 場（已排除 ${useBlock.single_snapshot_count ?? 0} 場單點快照）</div>
    <div class="table-wrap">
      <table class="data-table mono">
        <thead>
          <tr>
            <th>盤口</th>
            <th>樣本/Push</th>
            <th>Model Brier</th>
            <th>CLV%</th>
            <th>EV vs PM ROI</th>
            <th>EV vs Model ROI</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>ML 獨贏</td>
            <td>${ml.sample_size ?? 0} / 0</td>
            <td>${ml.brier_model ?? "--"}</td>
            <td>${fmtSignedPct(ml.avg_clv_model)}</td>
            <td>${fmtSignedPct(ml.ev_vs_pm?.roi)} (${ml.ev_vs_pm?.bets ?? 0})</td>
            <td>${fmtSignedPct(ml.ev_vs_model?.roi)} (${ml.ev_vs_model?.bets ?? 0})</td>
          </tr>
          <tr>
            <td>Spread 讓分</td>
            <td>${sp.sample_size ?? 0} / ${sp.push_count ?? 0}</td>
            <td>${sp.brier_model ?? "--"}</td>
            <td>--</td>
            <td>${fmtSignedPct(sp.ev_vs_pm?.roi)} (${sp.ev_vs_pm?.bets ?? 0})</td>
            <td>${fmtSignedPct(sp.ev_vs_model?.roi)} (${sp.ev_vs_model?.bets ?? 0})</td>
          </tr>
          <tr>
            <td>Total 大小分</td>
            <td>${tot.sample_size ?? 0} / ${tot.push_count ?? 0}</td>
            <td>${tot.brier_model ?? "--"}</td>
            <td>--</td>
            <td>--</td>
            <td>${fmtSignedPct(tot.ev_vs_model?.roi)} (${tot.ev_vs_model?.bets ?? 0})</td>
          </tr>
        </tbody>
      </table>
    </div>
  `;
}

function loadPaperBets() {
  try {
    const parsed = JSON.parse(localStorage.getItem(PAPER_BETS_KEY) || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function savePaperBets(bets) {
  localStorage.setItem(PAPER_BETS_KEY, JSON.stringify(bets));
}

function renderPaperBets() {
  const bets = loadPaperBets();
  const tbody = document.getElementById("paper-tbody");
  const summary = document.getElementById("paper-summary");
  const settled = bets.filter((b) => b.status === "WIN" || b.status === "LOSS");
  const wins = settled.filter((b) => b.status === "WIN").length;
  summary.textContent = settled.length ? `${bets.length} 筆 · ${wins}/${settled.length}` : `${bets.length} 筆`;

  if (!bets.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">尚無模擬注單，請於上方卡片點擊「+ 模擬」</td></tr>`;
    return;
  }
  tbody.innerHTML = bets
    .map(
      (b) => `
      <tr class="mono">
        <td>${escHtml(b.label || b.game_key)}</td>
        <td>${b.odds ? Number(b.odds).toFixed(2) : "--"}</td>
        <td>${fmtSignedPct(b.ev)}</td>
        <td>${fmtPct(b.stake ?? b.kelly_pct, 2)}</td>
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

function renderAll() {
  renderTopStatus();
  renderCombosSection();
  renderGamesList();
}

async function loadAll() {
  try {
    const [todayResp, histResp] = await Promise.all([
      fetch("./data/today.json", { cache: "no-store" }),
      fetch("./data/history_stats.json", { cache: "no-store" }),
    ]);
    if (!todayResp.ok) throw new Error(`today.json HTTP ${todayResp.status}`);
    todayData = await todayResp.json();
    historyData = histResp.ok ? await histResp.json() : { all_time: { sample_size: 0 }, post_calibration: { sample_size: 0 } };
    renderAll();
    renderHistory(historyData);
  } catch (err) {
    document.getElementById("combos-body").innerHTML = `<div class="empty-state">讀取失敗：${escHtml(err.message)}</div>`;
    document.getElementById("games-list").innerHTML = `<div class="empty-state">讀取失敗：${escHtml(err.message)}</div>`;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("primary-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-view]");
    if (!btn) return;
    activeView = btn.dataset.view;
    document.querySelectorAll("#primary-tabs .nav-tab").forEach((el) => {
      el.classList.toggle("active", el.dataset.view === activeView);
    });
    renderCombosSection();
    renderGamesList();
  });

  ["filter-pos-ev", "filter-high-liq", "filter-hide-inj-risk"].forEach((id) => {
    document.getElementById(id).addEventListener("change", renderGamesList);
  });
  document.getElementById("btn-refresh").addEventListener("click", loadAll);

  document.getElementById("combos-body").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action='add-combo-paper']");
    if (!btn) return;
    try {
      const data = JSON.parse(btn.dataset.payload);
      const bets = loadPaperBets();
      bets.unshift({
        id: `${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
        label: data.label,
        odds: data.odds,
        ev: data.ev,
        stake: data.stake,
        status: "PENDING",
      });
      savePaperBets(bets);
      renderPaperBets();
    } catch {
      // Ignore malformed payload
    }
  });

  document.getElementById("games-list").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action='toggle-detail']");
    if (!btn) return;
    const key = btn.dataset.key;
    if (expandedKeys.has(key)) expandedKeys.delete(key);
    else expandedKeys.add(key);
    renderGamesList();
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
