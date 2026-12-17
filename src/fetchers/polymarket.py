"""Polymarket Gamma API fetcher for active NBA game markets."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

logger = logging.getLogger(__name__)

GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events"
NBA_SERIES_ID = "10345"
try:
    ET_TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    ET_TZ = timezone(timedelta(hours=-5))
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NBA-EV-Research/1.0)"}
SLUG_RE = re.compile(r"^nba-([a-z0-9]+)-([a-z0-9]+)-(\d{4}-\d{2}-\d{2})$", re.IGNORECASE)


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_dt(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_polymarket_nba(timeout: float = 10.0) -> dict[str, Any]:
    """Fetch active NBA game moneyline/spread/total prices from Polymarket Gamma API."""
    errors: list[str] = []
    games: list[dict[str, Any]] = []
    cutoff_utc = datetime.now(timezone.utc) - timedelta(hours=36)

    try:
        with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout) as client:
            resp = client.get(
                GAMMA_EVENTS_URL,
                params={
                    "series_id": NBA_SERIES_ID,
                    "active": "true",
                    "closed": "false",
                    "limit": 100,
                },
            )
            resp.raise_for_status()
            events = resp.json()
            if not isinstance(events, list):
                raise ValueError("Unexpected Polymarket response format (expected list)")

            for ev in events:
                title = ev.get("title") or ""
                if " vs" not in title.lower():
                    continue

                start_raw = ev.get("startTime") or ev.get("eventDate") or ev.get("endDate")
                dt = _parse_dt(start_raw)
                if dt and dt < cutoff_utc:
                    continue

                slug = ev.get("slug") or ""
                slug_match = SLUG_RE.match(slug)
                away_slug_code = slug_match.group(1).upper() if slug_match else None
                home_slug_code = slug_match.group(2).upper() if slug_match else None
                et_date = slug_match.group(3) if slug_match else (
                    dt.astimezone(ET_TZ).strftime("%Y-%m-%d") if dt else None
                )

                moneyline: dict[str, Any] | None = None
                extra_lines: list[dict[str, Any]] = []

                for mkt in ev.get("markets") or []:
                    if mkt.get("closed"):
                        continue
                    q = (mkt.get("question") or "").strip()
                    outcomes = _parse_json_list(mkt.get("outcomes"))
                    prices = [_to_float(p) for p in _parse_json_list(mkt.get("outcomePrices"))]
                    if len(outcomes) != 2 or len(prices) != 2:
                        continue

                    mtype = (mkt.get("sportsMarketType") or "").lower()
                    is_ml = mtype == "moneyline" or (
                        not any(k in q.lower() for k in ("spread:", "o/u", "over/under", "total", "1h ", "1q "))
                        and (" vs" in q.lower() or q.lower() == title.lower())
                    )

                    if is_ml and moneyline is None:
                        moneyline = {
                            "market_id": str(mkt.get("id") or ""),
                            "question": q,
                            "outcomes": [
                                {"name": str(outcomes[0]), "price": prices[0]},
                                {"name": str(outcomes[1]), "price": prices[1]},
                            ],
                            "best_bid": _to_float(mkt.get("bestBid")),
                            "best_ask": _to_float(mkt.get("bestAsk")),
                            "volume": _to_float(mkt.get("volumeNum") or mkt.get("volume")),
                            "liquidity": _to_float(mkt.get("liquidityNum") or mkt.get("liquidity")),
                        }
                    elif mtype in {"spreads", "totals"} or q.lower().startswith(("spread:", "o/u")):
                        extra_lines.append(
                            {
                                "type": mtype or ("spread" if "spread" in q.lower() else "total"),
                                "question": q,
                                "line": _to_float(mkt.get("line")),
                                "outcomes": [
                                    {"name": str(outcomes[0]), "price": prices[0]},
                                    {"name": str(outcomes[1]), "price": prices[1]},
                                ],
                                "volume": _to_float(mkt.get("volumeNum") or mkt.get("volume")),
                            }
                        )

                if moneyline is None:
                    continue

                games.append(
                    {
                        "event_id": str(ev.get("id") or ""),
                        "slug": slug,
                        "title": title,
                        "et_date": et_date,
                        "start_time_utc": start_raw,
                        "away_hint": away_slug_code or moneyline["outcomes"][0]["name"],
                        "home_hint": home_slug_code or moneyline["outcomes"][1]["name"],
                        "event_volume": _to_float(ev.get("volume")),
                        "moneyline": moneyline,
                        "lines": extra_lines[:4],
                    }
                )
    except Exception as exc:
        msg = f"Polymarket fetch failed: {exc}"
        logger.warning(msg)
        errors.append(msg)

    return {
        "games": games,
        "meta": {
            "source": "polymarket",
            "count": len(games),
            "errors": errors,
        },
    }
