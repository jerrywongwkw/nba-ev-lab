"""NBA baseline prediction model (Net Rating, home court, B2B fatigue, injuries)."""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

logger = logging.getLogger(__name__)

TEAM_SCHEDULE_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{espn_id}/schedule"
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NBA-EV-Research/1.0)"}

STD_MARGIN = 13.0
HOME_COURT_ADV = 2.4
B2B_PENALTY = 1.8

try:
    _ET_ZONE = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    _ET_ZONE = None


def _to_et_date_str(utc_iso: str | None) -> str | None:
    if not utc_iso:
        return None
    try:
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        if _ET_ZONE is not None:
            return dt.astimezone(_ET_ZONE).strftime("%Y-%m-%d")
        y = dt.year
        mar_first_sun = 1 + (6 - datetime(y, 3, 1, tzinfo=timezone.utc).weekday()) % 7
        dst_start = datetime(y, 3, mar_first_sun + 7, 7, 0, tzinfo=timezone.utc)
        nov_first_sun = 1 + (6 - datetime(y, 11, 1, tzinfo=timezone.utc).weekday()) % 7
        dst_end = datetime(y, 11, nov_first_sun, 6, 0, tzinfo=timezone.utc)
        offset = -4 if dst_start <= dt < dst_end else -5
        return dt.astimezone(timezone(timedelta(hours=offset))).strftime("%Y-%m-%d")
    except ValueError:
        return None


def norm_cdf(z: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _parse_record_rating(record_str: str | None) -> float:
    """Convert W-L record string (e.g. '15-11') to an approximate point-margin prior."""
    if not record_str or "-" not in record_str:
        return 0.0
    try:
        parts = record_str.split("-")
        wins = int(parts[0])
        losses = int(parts[1])
        total = wins + losses
        if total == 0:
            return 0.0
        win_pct = min(0.95, max(0.05, wins / total))
        return round((win_pct - 0.5) * 24.0, 3)
    except (ValueError, IndexError):
        return 0.0


def fetch_team_schedule_history(espn_id: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Fetch completed games with scores and ET dates from ESPN public team schedule."""
    if not espn_id:
        return []
    url = TEAM_SCHEDULE_URL.format(espn_id=espn_id)
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout) as client:
            resp = client.get(url)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        logger.warning("Failed to fetch ESPN schedule for team %s: %s", espn_id, exc)
        return []

    completed_games: list[dict[str, Any]] = []
    for ev in payload.get("events") or []:
        comps = ev.get("competitions") or []
        if not comps:
            continue
        comp = comps[0]
        status_type = (comp.get("status") or {}).get("type") or {}
        if not status_type.get("completed"):
            continue

        game_et_date = _to_et_date_str(ev.get("date"))
        if not game_et_date:
            continue

        team_score = None
        opp_score = None
        for competitor in comp.get("competitors") or []:
            cid = str(competitor.get("id") or (competitor.get("team") or {}).get("id") or "")
            raw_score = competitor.get("score")
            val = raw_score.get("value") if isinstance(raw_score, dict) else raw_score
            try:
                pts = float(val)
            except (TypeError, ValueError):
                pts = None
            if cid == str(espn_id):
                team_score = pts
            else:
                opp_score = pts

        if team_score is None or opp_score is None:
            continue

        completed_games.append(
            {
                "et_date": game_et_date,
                "margin": team_score - opp_score,
            }
        )

    completed_games.sort(key=lambda g: g["et_date"])
    return completed_games


def compute_pregame_team_features(
    history: list[dict[str, Any]],
    target_et_date: str | None,
    record_fallback: str | None = None,
) -> dict[str, Any]:
    """Compute strictly pre-game net margin and rest days (anti-leakage: game_date < target_et_date)."""
    prior = [
        g for g in history
        if target_et_date is None or g["et_date"] < target_et_date
    ]
    record_rating = _parse_record_rating(record_fallback)
    if not prior:
        return {
            "games_played": 0,
            "season_margin": record_rating,
            "recent10_margin": record_rating,
            "net_rating": record_rating,
            "rest_days": None,
            "is_b2b": False,
        }

    # Cap single-game blowout margins at +/-16 to limit garbage-time noise
    margins = [max(-16.0, min(16.0, float(g["margin"]))) for g in prior]
    season_margin = sum(margins) / len(margins)
    recent10 = margins[-10:]
    recent10_margin = sum(recent10) / len(recent10)
    if record_fallback and "-" in record_fallback:
        net_rating = 0.40 * record_rating + 0.40 * season_margin + 0.20 * recent10_margin
    else:
        net_rating = 0.65 * season_margin + 0.35 * recent10_margin

    rest_days: int | None = None
    is_b2b = False
    if target_et_date:
        try:
            d_target = date.fromisoformat(target_et_date)
            d_last = date.fromisoformat(prior[-1]["et_date"])
            rest_days = max(0, (d_target - d_last).days - 1)
            is_b2b = rest_days == 0
        except ValueError:
            pass

    return {
        "games_played": len(prior),
        "season_margin": round(season_margin, 3),
        "recent10_margin": round(recent10_margin, 3),
        "net_rating": round(net_rating, 3),
        "rest_days": rest_days,
        "is_b2b": is_b2b,
    }


def score_injury_impact(injuries: list[dict[str, Any]]) -> dict[str, Any]:
    """Estimate point penalty from ESPN injury report statuses (Out vs Questionable/DTD)."""
    out_count = 0
    dtd_count = 0
    penalty = 0.0

    for item in injuries or []:
        status = (item.get("status") or "").strip().lower()
        if status in {"out", "suspension", "suspended"}:
            out_count += 1
            penalty += 0.8
        elif status in {"doubtful", "questionable", "day-to-day"}:
            dtd_count += 1
            penalty += 0.2

    capped_penalty = min(2.5, penalty)
    return {
        "out_count": out_count,
        "questionable_count": dtd_count,
        "penalty_pts": round(capped_penalty, 2),
        "high_risk": out_count >= 2 or capped_penalty >= 2.0,
    }


def predict_game(
    game: dict[str, Any],
    *,
    schedule_cache: dict[str, list[dict[str, Any]]] | None = None,
    market_prior: dict[str, float] | None = None,
    model_weight: float = 0.30,
) -> dict[str, Any]:
    """Predict expected home margin, raw/calibrated win probs, and spread cover probs."""
    cache = schedule_cache if schedule_cache is not None else {}
    away_id = str((game.get("away") or {}).get("espn_id") or "")
    home_id = str((game.get("home") or {}).get("espn_id") or "")
    et_date = game.get("et_date")

    for tid in (away_id, home_id):
        if tid and tid not in cache:
            cache[tid] = fetch_team_schedule_history(tid)

    away_feat = compute_pregame_team_features(
        cache.get(away_id, []),
        et_date,
        record_fallback=(game.get("away") or {}).get("record"),
    )
    home_feat = compute_pregame_team_features(
        cache.get(home_id, []),
        et_date,
        record_fallback=(game.get("home") or {}).get("record"),
    )

    injuries = game.get("injuries") or {}
    away_inj = score_injury_impact(injuries.get("away") or [])
    home_inj = score_injury_impact(injuries.get("home") or [])

    away_rest_adj = -B2B_PENALTY if away_feat["is_b2b"] else 0.0
    home_rest_adj = -B2B_PENALTY if home_feat["is_b2b"] else 0.0

    proj_margin = (
        (home_feat["net_rating"] - away_feat["net_rating"])
        + HOME_COURT_ADV
        + (home_rest_adj - away_rest_adj)
        + (away_inj["penalty_pts"] - home_inj["penalty_pts"])
    )

    p_raw_home_win = min(0.99, max(0.01, norm_cdf(proj_margin / STD_MARGIN)))
    p_raw_away_win = 1.0 - p_raw_home_win

    # Calibrate raw fundamental model against market prior (default 30% model / 70% market)
    calibrated = False
    if (
        market_prior
        and isinstance(market_prior.get("home"), (int, float))
        and isinstance(market_prior.get("away"), (int, float))
    ):
        w = min(1.0, max(0.0, float(model_weight)))
        p_home_win = min(0.99, max(0.01, w * p_raw_home_win + (1.0 - w) * float(market_prior["home"])))
        p_away_win = 1.0 - p_home_win
        calibrated = True
    else:
        p_home_win = p_raw_home_win
        p_away_win = p_raw_away_win

    # Extract home spread from primary ESPN book or Yahoo scraper
    home_spread = None
    books = (game.get("markets") or {}).get("espn_books") or []
    if books and books[0].get("spread") is not None:
        home_spread = float(books[0]["spread"])
    else:
        yahoo = (game.get("markets") or {}).get("yahoo_scraper") or {}
        if (yahoo.get("home") or {}).get("spread") is not None:
            home_spread = float(yahoo["home"]["spread"])

    p_home_spread = None
    p_away_spread = None
    if home_spread is not None:
        p_raw_home_spread = min(0.99, max(0.01, norm_cdf((proj_margin + home_spread) / STD_MARGIN)))
        w = min(1.0, max(0.0, float(model_weight))) if calibrated else 1.0
        p_home_spread = round(w * p_raw_home_spread + (1.0 - w) * 0.5, 6)
        p_away_spread = round(1.0 - p_home_spread, 6)

    injury_risk_flag = away_inj["high_risk"] or home_inj["high_risk"]

    return {
        "proj_margin": round(proj_margin, 3),
        "std_margin": STD_MARGIN,
        "calibrated_with_market": calibrated,
        "p_raw_win": {
            "away": round(p_raw_away_win, 6),
            "home": round(p_raw_home_win, 6),
        },
        "p_model_win": {
            "away": round(p_away_win, 6),
            "home": round(p_home_win, 6),
        },
        "p_model_away_win": round(p_away_win, 6),
        "p_model_home_win": round(p_home_win, 6),
        "home_spread": home_spread,
        "p_model_away_spread": p_away_spread,
        "p_model_home_spread": p_home_spread,
        "injury_risk_flag": injury_risk_flag,
        "features": {
            "away": {**away_feat, "injury": away_inj},
            "home": {**home_feat, "injury": home_inj},
        },
    }
