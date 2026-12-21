"""Strict anti-leakage walk-forward backtester and multi-market CLV settlement engine."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from fetchers.espn import fetch_espn_final_scores

CALIBRATION_START_DATE = "2026-12-18"


def compute_lagged_rolling_margins(games: list[dict[str, Any]], window: int = 10) -> list[float | None]:
    """Compute lagged rolling average margin strictly using prior games (.shift(1) semantics).

    Input games are sorted chronologically; index `i` receives the mean of games `[max(0, i-window):i]`,
    guaranteeing zero future information leakage from game `i` or later.
    """
    ordered = sorted(games, key=lambda g: str(g.get("et_date") or ""))
    shifted_margins: list[float | None] = [None]
    prior_values: list[float] = []

    for idx, g in enumerate(ordered):
        if idx > 0:
            slice_vals = prior_values[-window:]
            shifted_margins.append(round(sum(slice_vals) / len(slice_vals), 6))
        margin = g.get("margin")
        if margin is not None:
            prior_values.append(float(margin))
    return shifted_margins[: len(ordered)]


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
    return (1.0 + val / 100.0) if val >= 100.0 else (1.0 + 100.0 / abs(val))


def _compute_brier(probs: list[float], outcomes: list[int]) -> float | None:
    if not probs:
        return None
    return round(sum((p - y) ** 2 for p, y in zip(probs, outcomes)) / len(probs), 6)


def _compute_log_loss(probs: list[float], outcomes: list[int]) -> float | None:
    if not probs:
        return None
    eps = 1e-12
    total = 0.0
    for p, y in zip(probs, outcomes):
        pc = min(1.0 - eps, max(eps, p))
        total += -(y * math.log(pc) + (1 - y) * math.log(1.0 - pc))
    return round(total / len(probs), 6)


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def _summarize_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    ml_mod_p, ml_pm_p, ml_bk_p, ml_y = [], [], [], []
    ml_clv_mod, ml_clv_pm = [], []
    ml_roi_pm, ml_roi_mod = [], []

    sp_mod_p, sp_y = [], []
    sp_push = 0
    sp_roi_pm, sp_roi_mod = [], []

    tot_mod_p, tot_y = [], []
    tot_push = 0
    tot_roi_mod = []

    single_snap_count = 0

    for r in records:
        if r.get("single_snapshot"):
            single_snap_count += 1

        hw = r["home_won"]
        if r.get("p_model_home") is not None:
            ml_mod_p.append(r["p_model_home"])
            ml_y.append(hw)
            if r.get("p_pm_home") is not None:
                ml_pm_p.append(r["p_pm_home"])
            if r.get("p_book_home") is not None:
                ml_bk_p.append(r["p_book_home"])

        # Exclude single-snapshot games from real CLV% average
        if not r.get("single_snapshot"):
            if r.get("clv_model") is not None:
                ml_clv_mod.append(r["clv_model"])
            if r.get("clv_open_pm") is not None:
                ml_clv_pm.append(r["clv_open_pm"])

        if r.get("ml_ret_pm") is not None:
            ml_roi_pm.append(r["ml_ret_pm"])
        if r.get("ml_ret_model") is not None:
            ml_roi_mod.append(r["ml_ret_model"])

        sp = r.get("spread") or {}
        if sp.get("is_push"):
            sp_push += 1
        elif sp.get("p_model_home") is not None and sp.get("home_covered") is not None:
            sp_mod_p.append(sp["p_model_home"])
            sp_y.append(sp["home_covered"])
        if sp.get("ret_pm") is not None:
            sp_roi_pm.append(sp["ret_pm"])
        if sp.get("ret_model") is not None:
            sp_roi_mod.append(sp["ret_model"])

        tot = r.get("total") or {}
        if tot.get("is_push"):
            tot_push += 1
        elif tot.get("p_model_over") is not None and tot.get("over_hit") is not None:
            tot_mod_p.append(tot["p_model_over"])
            tot_y.append(tot["over_hit"])
        if tot.get("ret_model") is not None:
            tot_roi_mod.append(tot["ret_model"])

    ml_pm_y = [r["home_won"] for r in records if r.get("p_model_home") is not None and r.get("p_pm_home") is not None]
    ml_bk_y = [r["home_won"] for r in records if r.get("p_model_home") is not None and r.get("p_book_home") is not None]

    return {
        "sample_size": len(records),
        "single_snapshot_count": single_snap_count,
        "clv_sample_size": len(ml_clv_mod),
        "ml": {
            "sample_size": len(ml_y),
            "brier_model": _compute_brier(ml_mod_p, ml_y),
            "brier_pm": _compute_brier(ml_pm_p, ml_pm_y),
            "brier_book": _compute_brier(ml_bk_p, ml_bk_y),
            "log_loss_model": _compute_log_loss(ml_mod_p, ml_y),
            "log_loss_pm": _compute_log_loss(ml_pm_p, ml_pm_y),
            "log_loss_book": _compute_log_loss(ml_bk_p, ml_bk_y),
            "avg_clv_model": _avg(ml_clv_mod),
            "avg_clv_open_pm": _avg(ml_clv_pm),
            "ev_vs_pm": {"bets": len(ml_roi_pm), "roi": _avg(ml_roi_pm)},
            "ev_vs_model": {"bets": len(ml_roi_mod), "roi": _avg(ml_roi_mod)},
        },
        "spread": {
            "sample_size": len(sp_y),
            "push_count": sp_push,
            "brier_model": _compute_brier(sp_mod_p, sp_y),
            "ev_vs_pm": {"bets": len(sp_roi_pm), "roi": _avg(sp_roi_pm)},
            "ev_vs_model": {"bets": len(sp_roi_mod), "roi": _avg(sp_roi_mod)},
        },
        "total": {
            "sample_size": len(tot_y),
            "push_count": tot_push,
            "brier_model": _compute_brier(tot_mod_p, tot_y),
            "ev_vs_model": {"bets": len(tot_roi_mod), "roi": _avg(tot_roi_mod)},
        },
    }


def _settle_ml_return(
    ev_block: dict[str, Any] | None,
    away_ml: Any,
    home_ml: Any,
    home_won: int,
    fallback_candidates: list[dict[str, Any]] | None = None,
) -> float | None:
    if not ev_block:
        return None
    best_ev = ev_block.get("best")
    best_side = ev_block.get("best_side")
    best_market = ev_block.get("best_market")
    if best_ev is None or float(best_ev) <= 0.0:
        return None
    if best_side not in {"away", "home"}:
        if best_market == "ML_HOME":
            best_side = "home"
        elif best_market == "ML_AWAY":
            best_side = "away"
        else:
            return None

    odds = home_ml if best_side == "home" else away_ml
    dec = _american_to_decimal(odds)
    if dec is None and fallback_candidates:
        target_mkt = "ML_HOME" if best_side == "home" else "ML_AWAY"
        matched = next((c for c in fallback_candidates if c.get("market") == target_mkt), None)
        if matched and matched.get("decimal_odds"):
            dec = float(matched["decimal_odds"])
    if dec is None:
        return None
    won = (home_won == 1) if best_side == "home" else (home_won == 0)
    return round(dec - 1.0, 6) if won else -1.0


def _settle_line_return(
    ev_block: dict[str, Any] | None,
    side_a_label: str,
    side_b_label: str,
    odds_a: Any,
    odds_b: Any,
    diff: float,
) -> float | None:
    if not ev_block:
        return None
    best_ev = ev_block.get("best")
    best_side = ev_block.get("best_side")
    if best_ev is None or float(best_ev) <= 0.0 or best_side not in {side_a_label, side_b_label}:
        return None
    if abs(diff) < 1e-9:
        return 0.0  # Push refund
    dec = _american_to_decimal(odds_a if best_side == side_a_label else odds_b)
    if dec is None:
        return None
    won = (diff > 0) if best_side == side_a_label else (diff < 0)
    return round(dec - 1.0, 6) if won else -1.0


def settle_snapshots(
    snapshots_dir: Path,
    output_path: Path | None = None,
    *,
    final_scores: dict[str, dict[str, Any]] | None = None,
    fetch_missing_scores: bool = False,
    calibration_start_date: str = CALIBRATION_START_DATE,
) -> dict[str, Any]:
    """Aggregate historical snapshots into ML/Spread/Total CLV, Brier, Log Loss, and ROI.

    Splits metrics into `all_time` and `post_calibration` (>= 2026-12-18).
    Excludes single-snapshot games (`entry_ts == close_ts`) from average CLV%.
    Never fabricates mock data.
    """
    snapshots_dir = Path(snapshots_dir)
    by_game: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    all_slate_dates: set[str] = set()

    if snapshots_dir.exists():
        for fp in sorted(snapshots_dir.glob("*.json")):
            try:
                snap = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            sd = snap.get("slate_date_et")
            if sd:
                all_slate_dates.add(str(sd))
            ts = str(snap.get("generated_at_utc") or fp.stem)
            for game in snap.get("games") or []:
                gkey = game.get("game_key")
                if gkey:
                    by_game.setdefault(gkey, []).append((ts, game))

    # Identify games lacking a STATUS_FINAL observation in local snapshots
    resolved_scores: dict[str, dict[str, Any]] = dict(final_scores or {})
    if fetch_missing_scores and all_slate_dates:
        dates_needing_scores: set[str] = set()
        for gkey, obs_list in by_game.items():
            has_final = any(
                (g.get("status") or "") == "STATUS_FINAL"
                and _parse_score((g.get("away") or {}).get("score")) is not None
                and _parse_score((g.get("home") or {}).get("score")) is not None
                for _, g in obs_list
            )
            eid = str(obs_list[0][1].get("espn_event_id") or "")
            if not has_final and eid not in resolved_scores:
                et_date = obs_list[0][1].get("et_date") or gkey.split("_")[0]
                if et_date:
                    dates_needing_scores.add(str(et_date).replace("-", ""))
        if dates_needing_scores:
            fetched = fetch_espn_final_scores(sorted(dates_needing_scores))
            for eid, info in fetched.items():
                resolved_scores.setdefault(eid, info)

    records: list[dict[str, Any]] = []
    for gkey, obs_list in sorted(by_game.items()):
        obs_list.sort(key=lambda item: item[0])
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
        single_snapshot = entry_ts == close_ts

        # Prefer STATUS_FINAL snapshot score, fallback to backfilled ESPN final_scores
        away_score: float | None = None
        home_score: float | None = None
        final_obs = [(ts, g) for ts, g in obs_list if (g.get("status") or "") == "STATUS_FINAL"]
        if final_obs:
            _, final_game = final_obs[-1]
            away_score = _parse_score((final_game.get("away") or {}).get("score"))
            home_score = _parse_score((final_game.get("home") or {}).get("score"))
        if away_score is None or home_score is None:
            eid = str(entry_game.get("espn_event_id") or "")
            if eid in resolved_scores:
                away_score = _parse_score(resolved_scores[eid].get("away_score"))
                home_score = _parse_score(resolved_scores[eid].get("home_score"))
        if away_score is None or home_score is None:
            continue

        home_won = 1 if home_score > away_score else 0
        et_date = str(entry_game.get("et_date") or gkey.split("_")[0])
        ean = entry_game.get("analytics") or {}
        can = close_game.get("analytics") or {}
        ebooks = (entry_game.get("markets") or {}).get("espn_books") or []
        pbook = ebooks[0] if ebooks else {}

        p_model_home = (ean.get("p_model_win") or {}).get("home")
        p_pm_home = (ean.get("p_pm_fair") or {}).get("home")
        p_book_home = (ean.get("p_book_fair") or {}).get("home")
        p_close_home = (
            (can.get("p_pm_fair") or {}).get("home")
            or (can.get("p_book_fair") or {}).get("home")
        )

        clv_model = (
            round(float(p_close_home) - float(p_model_home), 6)
            if (not single_snapshot and p_model_home is not None and p_close_home is not None)
            else None
        )
        clv_open_pm = (
            round(float(p_close_home) - float(p_pm_home), 6)
            if (not single_snapshot and p_pm_home is not None and p_close_home is not None)
            else None
        )

        away_ml = ean.get("away_ml") if ean.get("away_ml") is not None else pbook.get("away_ml")
        home_ml = ean.get("home_ml") if ean.get("home_ml") is not None else pbook.get("home_ml")

        ev_pm_block = ean.get("ev_vs_pm")
        ev_mod_block = ean.get("ev_vs_model")
        if ev_mod_block is None and ean.get("best_market") in {"ML_AWAY", "ML_HOME"}:
            ev_mod_block = {
                "best": ean.get("best_ev"),
                "best_market": ean.get("best_market"),
            }

        ml_ret_pm = _settle_ml_return(ev_pm_block, away_ml, home_ml, home_won, ean.get("ev_candidates"))
        ml_ret_model = _settle_ml_return(ev_mod_block, away_ml, home_ml, home_won, ean.get("ev_candidates"))

        # Spread settlement (with integer Push refund)
        sa = ean.get("spread_analytics") or {}
        home_spread = sa.get("home_spread") if sa.get("home_spread") is not None else ean.get("home_spread")
        if home_spread is None:
            home_spread = pbook.get("spread")
        spread_info: dict[str, Any] = {}
        if home_spread is not None:
            sp_diff = (home_score - away_score) + float(home_spread)
            sp_is_push = abs(sp_diff) < 1e-9
            sp_probs = sa.get("model_probs") or {}
            p_sp_home = sp_probs.get("home_win")
            if p_sp_home is not None:
                non_push = max(1e-6, 1.0 - float(sp_probs.get("push") or 0.0))
                p_sp_home = round(float(p_sp_home) / non_push, 6)
            elif ean.get("p_model_home_spread") is not None:
                p_sp_home = float(ean["p_model_home_spread"])

            sp_away_odds = sa.get("away_spread_odds") if sa.get("away_spread_odds") is not None else pbook.get("away_spread_odds")
            sp_home_odds = sa.get("home_spread_odds") if sa.get("home_spread_odds") is not None else pbook.get("home_spread_odds")
            spread_info = {
                "home_spread": float(home_spread),
                "is_push": sp_is_push,
                "home_covered": None if sp_is_push else (1 if sp_diff > 0 else 0),
                "p_model_home": p_sp_home,
                "ret_pm": _settle_line_return(
                    sa.get("ev_spread_vs_pm"), "SPREAD_HOME", "SPREAD_AWAY", sp_home_odds, sp_away_odds, sp_diff
                ),
                "ret_model": _settle_line_return(
                    sa.get("ev_spread_vs_model"), "SPREAD_HOME", "SPREAD_AWAY", sp_home_odds, sp_away_odds, sp_diff
                ),
            }

        # Total settlement (with integer Push refund)
        ta = ean.get("total_analytics") or {}
        over_under = ta.get("over_under") if ta.get("over_under") is not None else ean.get("over_under")
        if over_under is None:
            over_under = pbook.get("over_under")
        total_info: dict[str, Any] = {}
        if over_under is not None:
            tot_diff = (home_score + away_score) - float(over_under)
            tot_is_push = abs(tot_diff) < 1e-9
            tp_probs = ta.get("model_probs") or {}
            p_over = tp_probs.get("over_win")
            if p_over is not None:
                non_push = max(1e-6, 1.0 - float(tp_probs.get("push") or 0.0))
                p_over = round(float(p_over) / non_push, 6)
            over_odds = ta.get("over_odds") if ta.get("over_odds") is not None else pbook.get("over_odds")
            under_odds = ta.get("under_odds") if ta.get("under_odds") is not None else pbook.get("under_odds")
            total_info = {
                "over_under": float(over_under),
                "is_push": tot_is_push,
                "over_hit": None if tot_is_push else (1 if tot_diff > 0 else 0),
                "p_model_over": p_over,
                "ret_model": _settle_line_return(
                    ta.get("ev_total_vs_model"), "TOTAL_OVER", "TOTAL_UNDER", over_odds, under_odds, tot_diff
                ),
            }

        records.append(
            {
                "game_key": gkey,
                "et_date": et_date,
                "entry_ts": entry_ts,
                "close_ts": close_ts,
                "single_snapshot": single_snapshot,
                "is_post_calibration": et_date >= calibration_start_date,
                "away_score": away_score,
                "home_score": home_score,
                "home_won": home_won,
                "p_model_home": p_model_home,
                "p_pm_home": p_pm_home,
                "p_book_home": p_book_home,
                "p_close_home": p_close_home,
                "clv": clv_model,
                "clv_model": clv_model,
                "clv_open_pm": clv_open_pm,
                "ml_ret_pm": ml_ret_pm,
                "ml_ret_model": ml_ret_model,
                "spread": spread_info,
                "total": total_info,
            }
        )

    all_time = _summarize_records(records)
    post_records = [r for r in records if r["is_post_calibration"]]
    post_calibration = _summarize_records(post_records)
    primary = post_calibration if post_calibration["sample_size"] > 0 else all_time

    stats = {
        "calibration_start_date": calibration_start_date,
        # Backward-compatible top-level summary (reflects post_calibration when available)
        "sample_size": all_time["sample_size"],
        "brier_score": primary["ml"]["brier_model"],
        "log_loss": primary["ml"]["log_loss_model"],
        "avg_clv": primary["ml"]["avg_clv_model"],
        "sim_bet_count": primary["ml"]["ev_vs_model"]["bets"],
        "roi": primary["ml"]["ev_vs_model"]["roi"],
        "all_time": all_time,
        "post_calibration": post_calibration,
        "records": records,
    }

    if output_path is not None:
        output_path = Path(output_path)
        payload = json.dumps(stats, ensure_ascii=False, separators=(",", ":"))
        if not output_path.exists() or output_path.read_text(encoding="utf-8") != payload:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(payload, encoding="utf-8")
    return stats
