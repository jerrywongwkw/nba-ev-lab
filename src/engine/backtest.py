"""Strict anti-leakage walk-forward backtester and CLV settlement engine."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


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


def settle_snapshots(
    snapshots_dir: Path,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Aggregate historical snapshots in data/snapshots/ into CLV, Brier, Log Loss, and ROI.

    Never fabricates mock records: returns an empty structure with sample_size=0 when
    no settled games or closing lines exist.
    """
    snapshots_dir = Path(snapshots_dir)
    by_game: dict[str, list[tuple[str, dict[str, Any]]]] = {}

    if snapshots_dir.exists():
        for fp in sorted(snapshots_dir.glob("*.json")):
            try:
                snap = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            ts = str(snap.get("generated_at_utc") or fp.stem)
            for game in snap.get("games") or []:
                gkey = game.get("game_key")
                if gkey:
                    by_game.setdefault(gkey, []).append((ts, game))

    records: list[dict[str, Any]] = []
    brier_probs: list[float] = []
    brier_outcomes: list[int] = []
    clv_values: list[float] = []
    roi_returns: list[float] = []

    for gkey, obs_list in sorted(by_game.items()):
        obs_list.sort(key=lambda item: item[0])
        pregame_obs = [
            (ts, g)
            for ts, g in obs_list
            if (g.get("status") or "") != "STATUS_FINAL"
            and (not g.get("start_time_utc") or ts <= str(g.get("start_time_utc")))
        ]
        final_obs = [
            (ts, g) for ts, g in obs_list if (g.get("status") or "") == "STATUS_FINAL"
        ]

        if not pregame_obs or not final_obs:
            continue

        entry_ts, entry_game = pregame_obs[0]
        close_ts, close_game = pregame_obs[-1]
        _, final_game = final_obs[-1]

        away_score = _parse_score((final_game.get("away") or {}).get("score"))
        home_score = _parse_score((final_game.get("home") or {}).get("score"))
        if away_score is None or home_score is None:
            continue

        home_won = 1 if home_score > away_score else 0
        entry_analytics = entry_game.get("analytics") or {}
        close_analytics = close_game.get("analytics") or {}

        p_model_home = (entry_analytics.get("p_model_win") or {}).get("home")
        p_close_home = (
            (close_analytics.get("p_pm_fair") or {}).get("home")
            or (close_analytics.get("p_book_fair") or {}).get("home")
        )

        clv_home = (
            round(float(p_close_home) - float(p_model_home), 6)
            if (p_model_home is not None and p_close_home is not None)
            else None
        )

        best_ev = entry_analytics.get("best_ev")
        best_market = entry_analytics.get("best_market")
        sim_return = None
        if best_ev is not None and best_ev > 0 and best_market in {"ML_AWAY", "ML_HOME"}:
            candidates = entry_analytics.get("ev_candidates") or []
            matched = next((c for c in candidates if c.get("market") == best_market), None)
            if matched and matched.get("decimal_odds"):
                won = (home_won == 1) if best_market == "ML_HOME" else (home_won == 0)
                sim_return = round(float(matched["decimal_odds"]) - 1.0, 6) if won else -1.0
                roi_returns.append(sim_return)

        if p_model_home is not None:
            brier_probs.append(float(p_model_home))
            brier_outcomes.append(home_won)
        if clv_home is not None:
            clv_values.append(clv_home)

        records.append(
            {
                "game_key": gkey,
                "entry_ts": entry_ts,
                "close_ts": close_ts,
                "home_won": home_won,
                "p_model_home": p_model_home,
                "p_close_home": p_close_home,
                "clv": clv_home,
                "sim_return": sim_return,
            }
        )

    stats = {
        "sample_size": len(records),
        "brier_score": _compute_brier(brier_probs, brier_outcomes),
        "log_loss": _compute_log_loss(brier_probs, brier_outcomes),
        "avg_clv": round(sum(clv_values) / len(clv_values), 6) if clv_values else None,
        "sim_bet_count": len(roi_returns),
        "roi": round(sum(roi_returns) / len(roi_returns), 6) if roi_returns else None,
        "records": records,
    }

    if output_path is not None:
        output_path = Path(output_path)
        payload = json.dumps(stats, ensure_ascii=False, separators=(",", ":"))
        if not output_path.exists() or output_path.read_text(encoding="utf-8") != payload:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(payload, encoding="utf-8")
    return stats
