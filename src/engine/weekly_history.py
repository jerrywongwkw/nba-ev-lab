"""Weekly settlement and history generator (Monday 06:00 HKT cycle, zero-cost static JSON)."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fetchers.espn import fetch_espn_final_scores

logger = logging.getLogger(__name__)

HKT = timezone(timedelta(hours=8))
CALIBRATION_CUTOFF = "2026-12-18"
CYCLE_RULE_TEXT = "每週一 06:00 HKT 自動結算"
MAX_DISPLAY_WEEKS = 12


def _parse_utc(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_score(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _american_to_decimal(odds: Any) -> float | None:
    if odds is None or isinstance(odds, bool):
        return None
    try:
        val = float(odds)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or (-100.0 < val < 100.0):
        return None
    return round((1.0 + val / 100.0) if val >= 100.0 else (1.0 + 100.0 / abs(val)), 4)


def _round_floats(obj: Any, digits: int = 3) -> Any:
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return round(obj, digits)
    if isinstance(obj, int):
        return obj
    if isinstance(obj, dict):
        return {k: _round_floats(v, digits) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_floats(v, digits) for v in obj]
    return obj


def _compute_brier(probs: list[float], outcomes: list[int]) -> float | None:
    if not probs:
        return None
    return round(sum((p - y) ** 2 for p, y in zip(probs, outcomes)) / len(probs), 6)


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def get_week_bucket(dt_utc: datetime) -> dict[str, str]:
    """Return the [Mon 06:00 HKT, next Mon 06:00 HKT) bucket containing `dt_utc`."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    dt_hkt = dt_utc.astimezone(HKT)
    shifted = dt_hkt - timedelta(hours=6)
    monday_date = shifted.date() - timedelta(days=shifted.weekday())
    sunday_date = monday_date + timedelta(days=6)

    start_hkt = datetime(monday_date.year, monday_date.month, monday_date.day, 6, 0, 0, tzinfo=HKT)
    end_hkt = start_hkt + timedelta(days=7)

    return {
        "week_id": f"{monday_date.isoformat()}_to_{sunday_date.isoformat()}",
        "label": f"{start_hkt.strftime('%m/%d')} – {end_hkt.strftime('%m/%d')}",
        "start_utc": start_hkt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_utc": end_hkt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "start_hkt": start_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "end_hkt": end_hkt.strftime("%Y-%m-%d %H:%M HKT"),
    }


def record_combos_to_ledger(
    recommended_combos: dict[str, Any] | None,
    ledger_path: Path,
    recorded_at_utc: str,
    slate_date_et: str | None,
    games: list[dict[str, Any]],
) -> int:
    """Append newly qualified parlays (2-leg / 3-leg) to data/combo_ledger.json without overwriting."""
    if not recommended_combos:
        return 0
    parlays = [
        *(recommended_combos.get("parlays_2") or []),
        *(recommended_combos.get("parlays_3") or []),
    ]
    qualified = [p for p in parlays if p.get("ev_qualified")]
    if not qualified:
        return 0

    games_by_key = {str(g.get("game_key") or ""): g for g in games}
    ledger_path = Path(ledger_path)
    if ledger_path.exists():
        try:
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ledger = {"combos": {}}
    else:
        ledger = {"combos": {}}
    combos_map: dict[str, Any] = ledger.setdefault("combos", {})

    added = 0
    for item in qualified:
        legs = item.get("legs") or []
        if len(legs) < 2:
            continue
        sig = "+".join(sorted(f"{leg['game_key']}:{leg['side']}" for leg in legs))
        combo_key = f"{item.get('combo_type')}|{sig}"
        if combo_key in combos_map:
            continue

        enriched_legs = []
        start_times = []
        et_dates = []
        for leg in legs:
            g = games_by_key.get(leg["game_key"], {})
            st = g.get("start_time_utc")
            if st:
                start_times.append(st)
            et_d = g.get("et_date") or str(leg["game_key"]).split("_")[0]
            if et_d:
                et_dates.append(str(et_d))
            enriched_legs.append(
                {
                    "game_key": leg["game_key"],
                    "espn_event_id": str(g.get("espn_event_id") or ""),
                    "et_date": et_d,
                    "start_time_utc": st,
                    "matchup": leg.get("matchup"),
                    "market_type": leg.get("market_type"),
                    "side": leg.get("side"),
                    "pick_label": leg.get("pick_label"),
                    "line": leg.get("line"),
                    "decimal_odds": leg.get("decimal_odds"),
                    "american_odds": leg.get("american_odds"),
                }
            )

        combos_map[combo_key] = {
            "combo_key": combo_key,
            "combo_type": item.get("combo_type"),
            "slate_date_et": slate_date_et,
            "recorded_at_utc": recorded_at_utc,
            "start_time_utc": min(start_times) if start_times else recorded_at_utc,
            "et_date": min(et_dates) if et_dates else str(slate_date_et or ""),
            "decimal_odds": item.get("decimal_odds"),
            "ev_combo": item.get("ev_combo"),
            "kelly_stake": item.get("kelly_stake"),
            "dual_track_positive": bool(item.get("dual_track_positive")),
            "legs": enriched_legs,
        }
        added += 1

    if added > 0:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(
            json.dumps(ledger, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
    return added


def compute_weekly_hash(payload: dict[str, Any]) -> str:
    """Compute SHA-256 excluding last_settled_at_hkt, rounding floats to 3 decimals."""
    meta = dict(payload.get("meta") or {})
    meta.pop("last_settled_at_hkt", None)
    comparable = _round_floats(
        {
            "meta": meta,
            "weeks": payload.get("weeks") or [],
        },
        digits=3,
    )
    canonical = json.dumps(comparable, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_weekly_history_if_changed(
    payload: dict[str, Any],
    output_path: Path,
) -> tuple[bool, str]:
    """Write weekly_history.json only when substantive content hash changed."""
    new_hash = compute_weekly_hash(payload)
    output_path = Path(output_path)
    if output_path.exists():
        try:
            existing = json.loads(output_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and compute_weekly_hash(existing) == new_hash:
                logger.info("weekly_history.json unchanged (SHA-256=%s); skipping write", new_hash[:12])
                return False, new_hash
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read existing %s: %s", output_path, exc)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return True, new_hash


def _fmt_signed(val: float | None) -> str:
    if val is None:
        return ""
    return f"+{val:g}" if val > 0 else f"{val:g}"


def _eval_track_stats(entries: list[dict[str, Any]]) -> dict[str, Any]:
    wins = sum(1 for e in entries if e["result"] == "WIN")
    losses = sum(1 for e in entries if e["result"] == "LOSS")
    pushes = sum(1 for e in entries if e["result"] == "PUSH")
    pending = sum(1 for e in entries if e["result"] == "PENDING")
    settled_pnls = [float(e["pnl_u"]) for e in entries if e["pnl_u"] is not None]
    bets = len(settled_pnls)
    net_u = round(sum(settled_pnls), 4) if bets else 0.0
    roi = round(net_u / bets, 6) if bets else None
    denom = wins + losses
    win_rate = round(wins / denom, 4) if denom else None
    return {
        "bets": bets,
        "pending": pending,
        "wins": wins,
        "losses": losses,
        "pushes": pushes,
        "win_rate": win_rate,
        "net_u": net_u,
        "roi": roi,
    }


def _settle_spread_side(
    side: str,
    home_spread: float,
    away_score: float | None,
    home_score: float | None,
    away_odds: Any,
    home_odds: Any,
) -> tuple[str, float | None, float | None]:
    dec = _american_to_decimal(home_odds if side == "SPREAD_HOME" else away_odds)
    if away_score is None or home_score is None:
        return "PENDING", None, dec
    diff = (home_score - away_score) + home_spread
    if abs(diff) < 1e-9:
        return "PUSH", 0.0, dec
    won = (diff > 0) if side == "SPREAD_HOME" else (diff < 0)
    if won:
        return "WIN", (round(dec - 1.0, 4) if dec else None), dec
    return "LOSS", -1.0, dec


def _settle_total_side(
    side: str,
    over_under: float,
    away_score: float | None,
    home_score: float | None,
    over_odds: Any,
    under_odds: Any,
) -> tuple[str, float | None, float | None]:
    dec = _american_to_decimal(over_odds if side == "TOTAL_OVER" else under_odds)
    if away_score is None or home_score is None:
        return "PENDING", None, dec
    diff = (home_score + away_score) - over_under
    if abs(diff) < 1e-9:
        return "PUSH", 0.0, dec
    won = (diff > 0) if side == "TOTAL_OVER" else (diff < 0)
    if won:
        return "WIN", (round(dec - 1.0, 4) if dec else None), dec
    return "LOSS", -1.0, dec


def _settle_ml_side(
    side: str,
    away_score: float | None,
    home_score: float | None,
    away_ml: Any,
    home_ml: Any,
) -> tuple[str, float | None, float | None]:
    is_home = side in {"home", "ML_HOME"}
    dec = _american_to_decimal(home_ml if is_home else away_ml)
    if away_score is None or home_score is None:
        return "PENDING", None, dec
    home_won = home_score > away_score
    won = home_won if is_home else (not home_won)
    if won:
        return "WIN", (round(dec - 1.0, 4) if dec else None), dec
    return "LOSS", -1.0, dec


def _settle_combo_entry(
    combo: dict[str, Any],
    scores_by_eid: dict[str, tuple[float, float]],
    scores_by_gkey: dict[str, tuple[float, float]],
) -> tuple[str, float | None, str]:
    leg_results: list[tuple[str, float]] = []
    score_parts: list[str] = []
    for leg in combo.get("legs") or []:
        eid = str(leg.get("espn_event_id") or "")
        gk = str(leg.get("game_key") or "")
        sc = scores_by_eid.get(eid) or scores_by_gkey.get(gk)
        dec = float(leg.get("decimal_odds") or 0.0)
        if sc is None:
            leg_results.append(("PENDING", dec))
            score_parts.append("待結算")
            continue
        aw_s, hm_s = sc
        score_parts.append(f"{int(aw_s)}-{int(hm_s)}")
        mtype = leg.get("market_type")
        side = str(leg.get("side") or "")
        line = float(leg.get("line") or 0.0)
        if mtype == "SPREAD":
            # leg["line"] is signed for that picked side (e.g. away +1.5 or home -1.5)
            diff = (aw_s - hm_s + line) if side == "SPREAD_AWAY" else (hm_s - aw_s + line)
            if abs(diff) < 1e-9:
                leg_results.append(("PUSH", 1.0))
            elif diff > 0:
                leg_results.append(("WIN", dec))
            else:
                leg_results.append(("LOSS", 0.0))
        elif mtype == "TOTAL":
            diff = (aw_s + hm_s) - line
            if abs(diff) < 1e-9:
                leg_results.append(("PUSH", 1.0))
            elif (diff > 0 and side == "TOTAL_OVER") or (diff < 0 and side == "TOTAL_UNDER"):
                leg_results.append(("WIN", dec))
            else:
                leg_results.append(("LOSS", 0.0))

    score_str = " / ".join(score_parts)
    if any(r == "LOSS" for r, _ in leg_results):
        return "LOSS", -1.0, score_str
    if any(r == "PENDING" for r, _ in leg_results):
        return "PENDING", None, score_str
    if all(r == "PUSH" for r, _ in leg_results):
        return "PUSH", 0.0, score_str
    eff_odds = math.prod(mult for _, mult in leg_results)
    return "WIN", round(eff_odds - 1.0, 4), score_str


def build_weekly_history(
    snapshots_dir: Path,
    output_path: Path | None = None,
    *,
    ledger_path: Path | None = None,
    final_scores: dict[str, dict[str, Any]] | None = None,
    fetch_missing_scores: bool = False,
    now_utc: datetime | None = None,
    calibration_cutoff: str = CALIBRATION_CUTOFF,
) -> dict[str, Any]:
    """Aggregate snapshots and combo ledger into weekly Monday 06:00 HKT buckets."""
    now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    current_bucket = get_week_bucket(now_dt)
    snapshots_dir = Path(snapshots_dir)

    by_game: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    all_dates: set[str] = set()
    if snapshots_dir.exists():
        for fp in sorted(snapshots_dir.glob("*.json")):
            try:
                snap = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            sd = snap.get("slate_date_et")
            if sd:
                all_dates.add(str(sd).replace("-", ""))
            ts = str(snap.get("generated_at_utc") or fp.stem)
            for game in snap.get("games") or []:
                gk = game.get("game_key")
                if gk:
                    by_game.setdefault(gk, []).append((ts, game))

    # Load optional combo ledger (never fabricates combos for older snapshots)
    ledger_combos: list[dict[str, Any]] = []
    if ledger_path is not None and Path(ledger_path).exists():
        try:
            ldata = json.loads(Path(ledger_path).read_text(encoding="utf-8"))
            ledger_combos = list((ldata.get("combos") or {}).values())
            for c in ledger_combos:
                for leg in c.get("legs") or []:
                    if leg.get("et_date"):
                        all_dates.add(str(leg["et_date"]).replace("-", ""))
        except (OSError, json.JSONDecodeError):
            ledger_combos = []

    resolved_scores: dict[str, dict[str, Any]] = dict(final_scores or {})
    if fetch_missing_scores and all_dates:
        dates_to_fetch: set[str] = set()
        for gk, obs in by_game.items():
            has_final = any(
                (g.get("status") or "") == "STATUS_FINAL"
                and _parse_score((g.get("away") or {}).get("score")) is not None
                and _parse_score((g.get("home") or {}).get("score")) is not None
                for _, g in obs
            )
            eid = str(obs[0][1].get("espn_event_id") or "")
            if not has_final and eid not in resolved_scores:
                et_d = obs[0][1].get("et_date") or gk.split("_")[0]
                if et_d:
                    dates_to_fetch.add(str(et_d).replace("-", ""))
        if dates_to_fetch:
            fetched = fetch_espn_final_scores(sorted(dates_to_fetch))
            for eid, info in fetched.items():
                resolved_scores.setdefault(eid, info)

    scores_by_eid: dict[str, tuple[float, float]] = {}
    scores_by_gkey: dict[str, tuple[float, float]] = {}

    weeks_store: dict[str, dict[str, Any]] = {}

    def _ensure_week(bucket: dict[str, str]) -> dict[str, Any]:
        wid = bucket["week_id"]
        if wid not in weeks_store:
            weeks_store[wid] = {
                "bucket": bucket,
                "records": [],
                "pre_calibration_count": 0,
                "pending_games": set(),
                "spread_brier_p": [],
                "spread_brier_y": [],
                "spread_settled": 0,
                "spread_pushes": 0,
                "spread_vs_model": [],
                "spread_vs_pm": [],
                "total_brier_p": [],
                "total_brier_y": [],
                "total_settled": 0,
                "total_pushes": 0,
                "total_vs_model": [],
                "ml_brier_p": [],
                "ml_brier_y": [],
                "ml_settled": 0,
                "ml_clv_model": [],
                "ml_clv_pm": [],
                "ml_vs_model": [],
                "ml_vs_pm": [],
                "combos_entries": [],
            }
        return weeks_store[wid]

    _ensure_week(current_bucket)

    for gk, obs_list in sorted(by_game.items()):
        obs_list.sort(key=lambda x: x[0])
        pregame_obs = [
            (ts, g)
            for ts, g in obs_list
            if (g.get("status") or "") != "STATUS_FINAL"
            and (not g.get("start_time_utc") or ts <= str(g.get("start_time_utc")))
        ]
        if not pregame_obs:
            continue

        entry_ts, entry_game = pregame_obs[0]
        close_ts, close_game = pregame_obs[-1]
        single_snap = entry_ts == close_ts

        start_dt = _parse_utc(entry_game.get("start_time_utc")) or _parse_utc(entry_ts)
        if start_dt is None:
            continue
        bucket = get_week_bucket(start_dt)
        ws = _ensure_week(bucket)

        eid = str(entry_game.get("espn_event_id") or "")
        et_date = str(entry_game.get("et_date") or gk.split("_")[0])
        pre_cal = et_date < calibration_cutoff

        # Resolve final scores
        away_score: float | None = None
        home_score: float | None = None
        final_obs = [(ts, g) for ts, g in obs_list if (g.get("status") or "") == "STATUS_FINAL"]
        if final_obs:
            _, fg = final_obs[-1]
            away_score = _parse_score((fg.get("away") or {}).get("score"))
            home_score = _parse_score((fg.get("home") or {}).get("score"))
        if away_score is None or home_score is None:
            if eid in resolved_scores:
                away_score = _parse_score(resolved_scores[eid].get("away_score"))
                home_score = _parse_score(resolved_scores[eid].get("home_score"))

        is_final = away_score is not None and home_score is not None
        if is_final:
            scores_by_eid[eid] = (away_score, home_score)
            scores_by_gkey[gk] = (away_score, home_score)
        else:
            ws["pending_games"].add(gk)

        if pre_cal:
            ws["pre_calibration_count"] += 1

        start_hkt = start_dt.astimezone(HKT).strftime("%m/%d %H:%M")
        away_abbr = str((entry_game.get("away") or {}).get("abbr") or "")
        home_abbr = str((entry_game.get("home") or {}).get("abbr") or "")
        matchup = f"{away_abbr} @ {home_abbr}"
        score_str = f"{int(away_score)}-{int(home_score)}" if is_final else "--"

        ean = entry_game.get("analytics") or {}
        can = close_game.get("analytics") or {}
        ebooks = (entry_game.get("markets") or {}).get("espn_books") or []
        pbook = ebooks[0] if ebooks else {}

        # --- 1) SPREAD ---
        sa = ean.get("spread_analytics") or {}
        hs = sa.get("home_spread") if sa.get("home_spread") is not None else ean.get("home_spread")
        if hs is None:
            hs = pbook.get("spread")
        if hs is not None:
            hs_f = float(hs)
            sp_aw_odds = sa.get("away_spread_odds") if sa.get("away_spread_odds") is not None else pbook.get("away_spread_odds")
            sp_hm_odds = sa.get("home_spread_odds") if sa.get("home_spread_odds") is not None else pbook.get("home_spread_odds")
            ev_sp_mod = sa.get("ev_spread_vs_model") or {}
            ev_sp_pm = sa.get("ev_spread_vs_pm") or {}

            if not pre_cal and is_final:
                sp_diff = (home_score - away_score) + hs_f
                if abs(sp_diff) < 1e-9:
                    ws["spread_pushes"] += 1
                else:
                    ws["spread_settled"] += 1
                    mp = sa.get("model_probs") or {}
                    if mp.get("home_win") is not None:
                        non_push = max(1e-6, 1.0 - float(mp.get("push") or 0.0))
                        ws["spread_brier_p"].append(float(mp["home_win"]) / non_push)
                        ws["spread_brier_y"].append(1 if sp_diff > 0 else 0)

            # Evaluate +EV bets for vs_model and vs_pm independently
            mod_side = ev_sp_mod.get("best_side") if (ev_sp_mod.get("best") or 0) > 0 else None
            pm_side = ev_sp_pm.get("best_side") if (ev_sp_pm.get("best") or 0) > 0 else None
            if not pre_cal:
                if mod_side in {"SPREAD_AWAY", "SPREAD_HOME"}:
                    res_m, pnl_m, _ = _settle_spread_side(mod_side, hs_f, away_score, home_score, sp_aw_odds, sp_hm_odds)
                    ws["spread_vs_model"].append({"result": res_m, "pnl_u": pnl_m})
                if pm_side in {"SPREAD_AWAY", "SPREAD_HOME"}:
                    res_p, pnl_p, _ = _settle_spread_side(pm_side, hs_f, away_score, home_score, sp_aw_odds, sp_hm_odds)
                    ws["spread_vs_pm"].append({"result": res_p, "pnl_u": pnl_p})

            # Pick display row for Spread
            disp_side = pm_side or mod_side or ev_sp_mod.get("best_side") or "SPREAD_HOME"
            disp_track = "dual" if (mod_side and pm_side and mod_side == pm_side) else ("vs_pm" if pm_side else ("vs_model" if mod_side else "watch"))
            stake_u = 1.0 if (mod_side or pm_side) else 0.0
            res_d, pnl_d, dec_d = _settle_spread_side(disp_side, hs_f, away_score, home_score, sp_aw_odds, sp_hm_odds)
            disp_line = -hs_f if disp_side == "SPREAD_AWAY" else hs_f
            disp_team = away_abbr if disp_side == "SPREAD_AWAY" else home_abbr
            ws["records"].append(
                {
                    "start_hkt": start_hkt,
                    "start_time_utc": entry_game.get("start_time_utc"),
                    "game_key": gk,
                    "matchup": matchup,
                    "market": "SPREAD",
                    "pick_label": f"{disp_team} {_fmt_signed(disp_line)}",
                    "line": disp_line,
                    "odds": dec_d,
                    "track": disp_track,
                    "stake_u": stake_u,
                    "score": score_str,
                    "result": res_d,
                    "pnl_u": (pnl_d if stake_u > 0 else 0.0) if res_d != "PENDING" else None,
                    "pre_calibration": pre_cal,
                }
            )

        # --- 2) TOTAL ---
        ta = ean.get("total_analytics") or {}
        ou = ta.get("over_under") if ta.get("over_under") is not None else ean.get("over_under")
        if ou is None:
            ou = pbook.get("over_under")
        if ou is not None:
            ou_f = float(ou)
            ov_odds = ta.get("over_odds") if ta.get("over_odds") is not None else pbook.get("over_odds")
            un_odds = ta.get("under_odds") if ta.get("under_odds") is not None else pbook.get("under_odds")
            ev_tot_mod = ta.get("ev_total_vs_model") or {}

            if not pre_cal and is_final:
                t_diff = (away_score + home_score) - ou_f
                if abs(t_diff) < 1e-9:
                    ws["total_pushes"] += 1
                else:
                    ws["total_settled"] += 1
                    tp = ta.get("model_probs") or {}
                    if tp.get("over_win") is not None:
                        non_push = max(1e-6, 1.0 - float(tp.get("push") or 0.0))
                        ws["total_brier_p"].append(float(tp["over_win"]) / non_push)
                        ws["total_brier_y"].append(1 if t_diff > 0 else 0)

            tot_side = ev_tot_mod.get("best_side") if (ev_tot_mod.get("best") or 0) > 0 else None
            if not pre_cal and tot_side in {"TOTAL_OVER", "TOTAL_UNDER"}:
                res_t, pnl_t, _ = _settle_total_side(tot_side, ou_f, away_score, home_score, ov_odds, un_odds)
                ws["total_vs_model"].append({"result": res_t, "pnl_u": pnl_t})

            disp_t_side = tot_side or ev_tot_mod.get("best_side") or "TOTAL_OVER"
            stake_u = 1.0 if tot_side else 0.0
            res_td, pnl_td, dec_td = _settle_total_side(disp_t_side, ou_f, away_score, home_score, ov_odds, un_odds)
            ws["records"].append(
                {
                    "start_hkt": start_hkt,
                    "start_time_utc": entry_game.get("start_time_utc"),
                    "game_key": gk,
                    "matchup": matchup,
                    "market": "TOTAL",
                    "pick_label": f"{'Over' if disp_t_side == 'TOTAL_OVER' else 'Under'} {ou_f:g}",
                    "line": ou_f,
                    "odds": dec_td,
                    "track": "vs_model" if tot_side else "watch",
                    "stake_u": stake_u,
                    "score": score_str,
                    "result": res_td,
                    "pnl_u": (pnl_td if stake_u > 0 else 0.0) if res_td != "PENDING" else None,
                    "pre_calibration": pre_cal,
                }
            )

        # --- 3) ML ---
        away_ml = ean.get("away_ml") if ean.get("away_ml") is not None else pbook.get("away_ml")
        home_ml = ean.get("home_ml") if ean.get("home_ml") is not None else pbook.get("home_ml")
        ev_ml_pm = ean.get("ev_vs_pm") or {}
        ev_ml_mod = ean.get("ev_vs_model") or {}
        if not ev_ml_mod and ean.get("best_market") in {"ML_AWAY", "ML_HOME"}:
            ev_ml_mod = {"best": ean.get("best_ev"), "best_side": "home" if ean.get("best_market") == "ML_HOME" else "away"}

        p_mod_h = (ean.get("p_model_win") or {}).get("home")
        p_pm_h = (ean.get("p_pm_fair") or {}).get("home")
        p_close_h = (can.get("p_pm_fair") or {}).get("home") or (can.get("p_book_fair") or {}).get("home")

        if not pre_cal and is_final:
            ws["ml_settled"] += 1
            if p_mod_h is not None:
                ws["ml_brier_p"].append(float(p_mod_h))
                ws["ml_brier_y"].append(1 if home_score > away_score else 0)
            if not single_snap and p_close_h is not None:
                if p_mod_h is not None:
                    ws["ml_clv_model"].append(float(p_close_h) - float(p_mod_h))
                if p_pm_h is not None:
                    ws["ml_clv_pm"].append(float(p_close_h) - float(p_pm_h))

        ml_mod_side = ev_ml_mod.get("best_side") if (ev_ml_mod.get("best") or 0) > 0 else None
        ml_pm_side = ev_ml_pm.get("best_side") if (ev_ml_pm.get("best") or 0) > 0 else None
        if not pre_cal:
            if ml_mod_side in {"away", "home", "ML_AWAY", "ML_HOME"}:
                res_mm, pnl_mm, _ = _settle_ml_side(ml_mod_side, away_score, home_score, away_ml, home_ml)
                ws["ml_vs_model"].append({"result": res_mm, "pnl_u": pnl_mm})
            if ml_pm_side in {"away", "home", "ML_AWAY", "ML_HOME"}:
                res_mp, pnl_mp, _ = _settle_ml_side(ml_pm_side, away_score, home_score, away_ml, home_ml)
                ws["ml_vs_pm"].append({"result": res_mp, "pnl_u": pnl_mp})

        disp_ml_side = ml_pm_side or ml_mod_side or ev_ml_mod.get("best_side") or "home"
        stake_ml = 1.0 if (ml_mod_side or ml_pm_side) else 0.0
        res_md, pnl_md, dec_md = _settle_ml_side(disp_ml_side, away_score, home_score, away_ml, home_ml)
        is_home_ml = disp_ml_side in {"home", "ML_HOME"}
        ws["records"].append(
            {
                "start_hkt": start_hkt,
                "start_time_utc": entry_game.get("start_time_utc"),
                "game_key": gk,
                "matchup": matchup,
                "market": "ML",
                "pick_label": f"{home_abbr if is_home_ml else away_abbr} ML",
                "line": None,
                "odds": dec_md,
                "track": "dual" if (ml_mod_side and ml_pm_side and ml_mod_side == ml_pm_side) else ("vs_pm" if ml_pm_side else ("vs_model" if ml_mod_side else "watch")),
                "stake_u": stake_ml,
                "score": score_str,
                "result": res_md,
                "pnl_u": (pnl_md if stake_ml > 0 else 0.0) if res_md != "PENDING" else None,
                "pre_calibration": pre_cal,
            }
        )

    # --- 4) COMBOS FROM LEDGER (honest tracking only for recorded recommended_combos) ---
    for combo in sorted(ledger_combos, key=lambda c: str(c.get("start_time_utc") or "")):
        st_dt = _parse_utc(combo.get("start_time_utc")) or _parse_utc(combo.get("recorded_at_utc"))
        if st_dt is None:
            continue
        bucket = get_week_bucket(st_dt)
        ws = _ensure_week(bucket)
        et_d = str(combo.get("et_date") or "")
        pre_cal = bool(et_d and et_d < calibration_cutoff)
        res_c, pnl_c, score_c = _settle_combo_entry(combo, scores_by_eid, scores_by_gkey)
        if res_c == "PENDING":
            ws["pending_games"].add(combo["combo_key"])
        if not pre_cal:
            ws["combos_entries"].append({"result": res_c, "pnl_u": pnl_c})
        legs = combo.get("legs") or []
        ws["records"].append(
            {
                "start_hkt": st_dt.astimezone(HKT).strftime("%m/%d %H:%M"),
                "start_time_utc": combo.get("start_time_utc"),
                "game_key": combo["combo_key"],
                "matchup": " + ".join(str(leg.get("matchup") or "") for leg in legs),
                "market": "COMBO",
                "pick_label": f"{combo.get('combo_type')} (" + " + ".join(str(leg.get("pick_label") or "") for leg in legs) + ")",
                "line": None,
                "odds": combo.get("decimal_odds"),
                "track": "dual" if combo.get("dual_track_positive") else "combo",
                "stake_u": 1.0,
                "score": score_c,
                "result": res_c,
                "pnl_u": pnl_c,
                "pre_calibration": pre_cal,
            }
        )

    # Assemble sorted weeks array (newest first)
    weeks_list: list[dict[str, Any]] = []
    latest_closed_week_id: str | None = None

    for wid in sorted(weeks_store.keys(), reverse=True):
        ws = weeks_store[wid]
        b = ws["bucket"]
        pending_cnt = len(ws["pending_games"])
        if wid == current_bucket["week_id"]:
            state = "IN_PROGRESS"
        elif pending_cnt > 0:
            state = "SETTLING_PENDING"
        else:
            state = "FINALIZED"

        if wid != current_bucket["week_id"] and latest_closed_week_id is None:
            latest_closed_week_id = wid

        ws["records"].sort(key=lambda r: (str(r.get("start_time_utc") or ""), r["game_key"], r["market"]), reverse=True)
        weeks_list.append(
            {
                "week_id": wid,
                "label": b["label"],
                "start_utc": b["start_utc"],
                "end_utc": b["end_utc"],
                "start_hkt": b["start_hkt"],
                "end_hkt": b["end_hkt"],
                "state": state,
                "pending_count": pending_cnt,
                "pre_calibration_count": ws["pre_calibration_count"],
                "summary": {
                    "spread": {
                        "settled": ws["spread_settled"],
                        "pushes": ws["spread_pushes"],
                        "brier": _compute_brier(ws["spread_brier_p"], ws["spread_brier_y"]),
                        "ev_vs_model": _eval_track_stats(ws["spread_vs_model"]),
                        "ev_vs_pm": _eval_track_stats(ws["spread_vs_pm"]),
                    },
                    "total": {
                        "settled": ws["total_settled"],
                        "pushes": ws["total_pushes"],
                        "brier": _compute_brier(ws["total_brier_p"], ws["total_brier_y"]),
                        "ev_vs_model": _eval_track_stats(ws["total_vs_model"]),
                    },
                    "ml": {
                        "settled": ws["ml_settled"],
                        "brier": _compute_brier(ws["ml_brier_p"], ws["ml_brier_y"]),
                        "avg_clv_model": _avg(ws["ml_clv_model"]),
                        "avg_clv_pm": _avg(ws["ml_clv_pm"]),
                        "ev_vs_model": _eval_track_stats(ws["ml_vs_model"]),
                        "ev_vs_pm": _eval_track_stats(ws["ml_vs_pm"]),
                    },
                    "combos": _eval_track_stats(ws["combos_entries"]),
                },
                "records": ws["records"],
            }
        )

    total_available_weeks = len(weeks_list)
    display_weeks = weeks_list[:MAX_DISPLAY_WEEKS]

    payload = {
        "meta": {
            "cycle_rule": CYCLE_RULE_TEXT,
            "window_weeks": MAX_DISPLAY_WEEKS,
            "total_available_weeks": total_available_weeks,
            "current_week_id": current_bucket["week_id"],
            "latest_closed_week_id": latest_closed_week_id,
            "next_settlement_hkt": current_bucket["end_hkt"],
            "last_settled_at_hkt": now_dt.astimezone(HKT).strftime("%Y-%m-%d %H:%M HKT"),
            "calibration_cutoff": calibration_cutoff,
        },
        "weeks": display_weeks,
    }

    if output_path is not None:
        changed, content_hash = write_weekly_history_if_changed(payload, Path(output_path))
        payload["_changed"] = changed
        payload["_sha256"] = content_hash
    return payload
