"""ESPN public NBA API fetcher (scoreboard, odds/pickcenter, and injury reports)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

logger = logging.getLogger(__name__)

SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NBA-EV-Research/1.0)"}

try:
    _ET_ZONE = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    _ET_ZONE = None


def _et_now() -> datetime:
    now_utc = datetime.now(timezone.utc)
    if _ET_ZONE is not None:
        return now_utc.astimezone(_ET_ZONE)
    # Fallback EST/EDT (2nd Sun Mar .. 1st Sun Nov) when system lacks tzdata
    y = now_utc.year
    mar_first_sun = 1 + (6 - datetime(y, 3, 1, tzinfo=timezone.utc).weekday()) % 7
    dst_start = datetime(y, 3, mar_first_sun + 7, 7, 0, tzinfo=timezone.utc)
    nov_first_sun = 1 + (6 - datetime(y, 11, 1, tzinfo=timezone.utc).weekday()) % 7
    dst_end = datetime(y, 11, nov_first_sun, 6, 0, tzinfo=timezone.utc)
    offset = -4 if dst_start <= now_utc < dst_end else -5
    return now_utc.astimezone(timezone(timedelta(hours=offset)))


def _to_et_date(utc_iso: str | None) -> str | None:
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


def _parse_line_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    txt = str(raw).strip().upper()
    if txt in {"PK", "EVEN"}:
        return 0.0
    txt = txt.lstrip("OU")
    try:
        return float(txt)
    except ValueError:
        return None


def _parse_odds_int(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    txt = str(raw).strip().upper()
    if txt == "EVEN":
        return 100
    try:
        return int(float(txt))
    except ValueError:
        return None


def _parse_pickcenter(pickcenter: list[dict[str, Any]]) -> list[dict[str, Any]]:
    books: list[dict[str, Any]] = []
    for entry in pickcenter or []:
        provider = (entry.get("provider") or {}).get("name")
        away_odds = entry.get("awayTeamOdds") or {}
        home_odds = entry.get("homeTeamOdds") or {}
        ps_home_open = ((entry.get("pointSpread") or {}).get("home") or {}).get("open") or {}
        tot_over_open = ((entry.get("total") or {}).get("over") or {}).get("open") or {}
        ml_away_open = ((entry.get("moneyline") or {}).get("away") or {}).get("open") or {}
        ml_home_open = ((entry.get("moneyline") or {}).get("home") or {}).get("open") or {}
        books.append(
            {
                "provider": provider,
                "details": entry.get("details"),
                "spread": entry.get("spread"),
                "open_spread": _parse_line_float(ps_home_open.get("line")),
                "over_under": entry.get("overUnder"),
                "open_over_under": _parse_line_float(tot_over_open.get("line")),
                "over_odds": entry.get("overOdds"),
                "under_odds": entry.get("underOdds"),
                "away_ml": away_odds.get("moneyLine"),
                "open_away_ml": _parse_odds_int(ml_away_open.get("odds")),
                "away_spread_odds": away_odds.get("spreadOdds"),
                "home_ml": home_odds.get("moneyLine"),
                "open_home_ml": _parse_odds_int(ml_home_open.get("odds")),
                "home_spread_odds": home_odds.get("spreadOdds"),
            }
        )
    return books


def _parse_injuries(injuries_raw: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_team_id: dict[str, list[dict[str, Any]]] = {}
    for team_block in injuries_raw or []:
        team_info = team_block.get("team") or {}
        team_id = str(team_info.get("id") or "")
        items: list[dict[str, Any]] = []
        for item in team_block.get("injuries") or []:
            athlete = item.get("athlete") or {}
            position = (athlete.get("position") or {}).get("abbreviation")
            items.append(
                {
                    "player": athlete.get("displayName") or athlete.get("fullName"),
                    "position": position,
                    "status": item.get("status"),
                    "detail": item.get("shortComment") or item.get("longComment"),
                    "updated": item.get("date"),
                }
            )
        if team_id:
            by_team_id[team_id] = items
    return by_team_id


def fetch_espn_games(date_yyyymmdd: str | None = None, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch NBA scoreboard games and per-game summary odds/injuries from ESPN."""
    target_date = date_yyyymmdd or _et_now().strftime("%Y%m%d")
    errors: list[str] = []
    games: list[dict[str, Any]] = []

    try:
        with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout) as client:
            resp = client.get(SCOREBOARD_URL, params={"dates": target_date})
            resp.raise_for_status()
            payload = resp.json()

            events = payload.get("events") or []
            for ev in events:
                event_id = str(ev.get("id") or "")
                comps = ev.get("competitions") or []
                if not comps:
                    continue
                comp = comps[0]
                competitors = comp.get("competitors") or []
                home_raw = next((c for c in competitors if c.get("homeAway") == "home"), None)
                away_raw = next((c for c in competitors if c.get("homeAway") == "away"), None)
                if not home_raw or not away_raw:
                    continue

                def _team_obj(c: dict[str, Any]) -> dict[str, Any]:
                    t = c.get("team") or {}
                    recs = c.get("records") or []
                    return {
                        "espn_id": str(t.get("id") or ""),
                        "espn_abbr": t.get("abbreviation"),
                        "display_name": t.get("displayName"),
                        "score": c.get("score"),
                        "record": recs[0].get("summary") if recs else None,
                    }

                home = _team_obj(home_raw)
                away = _team_obj(away_raw)

                summary_books: list[dict[str, Any]] = []
                injuries_by_team: dict[str, list[dict[str, Any]]] = {}
                try:
                    sum_resp = client.get(SUMMARY_URL, params={"event": event_id})
                    sum_resp.raise_for_status()
                    sum_data = sum_resp.json()
                    summary_books = _parse_pickcenter(sum_data.get("pickcenter") or [])
                    injuries_by_team = _parse_injuries(sum_data.get("injuries") or [])
                except Exception as exc:
                    msg = f"ESPN summary failed for event {event_id}: {exc}"
                    logger.warning(msg)
                    errors.append(msg)

                if not summary_books and comp.get("odds"):
                    summary_books = _parse_pickcenter(comp.get("odds") or [])

                status_type = (ev.get("status") or {}).get("type") or {}
                games.append(
                    {
                        "espn_event_id": event_id,
                        "short_name": ev.get("shortName"),
                        "start_time_utc": ev.get("date"),
                        "et_date": _to_et_date(ev.get("date")),
                        "status": status_type.get("name"),
                        "status_detail": status_type.get("shortDetail"),
                        "venue": (comp.get("venue") or {}).get("fullName"),
                        "away": away,
                        "home": home,
                        "odds": summary_books,
                        "injuries": {
                            "away": injuries_by_team.get(away["espn_id"], []),
                            "home": injuries_by_team.get(home["espn_id"], []),
                        },
                    }
                )
    except Exception as exc:
        msg = f"ESPN scoreboard fetch failed: {exc}"
        logger.warning(msg)
        errors.append(msg)

    return {
        "games": games,
        "meta": {
            "source": "espn",
            "target_date_et": target_date,
            "count": len(games),
            "errors": errors,
        },
    }


def fetch_espn_final_scores(
    dates_yyyymmdd: list[str],
    timeout: float = 10.0,
) -> dict[str, dict[str, Any]]:
    """Fetch completed NBA game scores across one or more ET dates (keyed by espn_event_id)."""
    unique_dates = sorted({str(d).replace("-", "") for d in dates_yyyymmdd if d})
    results: dict[str, dict[str, Any]] = {}
    if not unique_dates:
        return results

    with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout) as client:
        for d in unique_dates:
            try:
                resp = client.get(SCOREBOARD_URL, params={"dates": d})
                resp.raise_for_status()
                payload = resp.json()
            except Exception as exc:
                logger.warning("ESPN final scores fetch failed for date %s: %s", d, exc)
                continue

            for ev in payload.get("events") or []:
                status_type = (ev.get("status") or {}).get("type") or {}
                if not status_type.get("completed"):
                    continue
                comps = ev.get("competitions") or []
                if not comps:
                    continue
                competitors = comps[0].get("competitors") or []
                away_raw = next((c for c in competitors if c.get("homeAway") == "away"), None)
                home_raw = next((c for c in competitors if c.get("homeAway") == "home"), None)
                if not away_raw or not home_raw:
                    continue
                try:
                    away_score = float(away_raw.get("score"))
                    home_score = float(home_raw.get("score"))
                except (TypeError, ValueError):
                    continue

                eid = str(ev.get("id") or "")
                if eid:
                    results[eid] = {
                        "espn_event_id": eid,
                        "et_date": _to_et_date(ev.get("date")),
                        "away_score": away_score,
                        "home_score": home_score,
                        "status": "STATUS_FINAL",
                    }
    return results
