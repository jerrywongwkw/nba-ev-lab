"""Kalshi public API fetcher for open NBA single-game markets (KXNBAGAME)."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

KALSHI_EVENTS_URL = "https://api.elections.kalshi.com/trade-api/v2/events"
SERIES_TICKER = "KXNBAGAME"
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NBA-EV-Research/1.0)"}
TICKER_DATE_RE = re.compile(r"^KXNBAGAME-(\d{2}[A-Z]{3}\d{2})")
SUBTITLE_VS_RE = re.compile(r"^([A-Z]{2,4})\s+vs\.?\s+([A-Z]{2,4})\b", re.IGNORECASE)


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_kalshi_date(code: str) -> str | None:
    try:
        return datetime.strptime(code.upper(), "%y%b%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _extract_price(mkt: dict[str, Any], dollar_key: str, cent_key: str) -> float | None:
    d_val = _to_float(mkt.get(dollar_key))
    if d_val is not None:
        return d_val
    c_val = _to_float(mkt.get(cent_key))
    if c_val is not None:
        return round(c_val / 100.0, 4)
    return None


def fetch_kalshi_nba(timeout: float = 10.0, max_pages: int = 5) -> dict[str, Any]:
    """Fetch open NBA game win markets from Kalshi's public trade-api v2."""
    errors: list[str] = []
    games: list[dict[str, Any]] = []
    cursor: str | None = None

    try:
        with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout) as client:
            for _ in range(max_pages):
                params: dict[str, Any] = {
                    "status": "open",
                    "series_ticker": SERIES_TICKER,
                    "with_nested_markets": "true",
                    "limit": 100,
                }
                if cursor:
                    params["cursor"] = cursor

                resp = client.get(KALSHI_EVENTS_URL, params=params)
                resp.raise_for_status()
                data = resp.json()

                for ev in data.get("events") or []:
                    ev_ticker = ev.get("event_ticker") or ""
                    et_date: str | None = None
                    away_hint: str | None = None
                    home_hint: str | None = None

                    m = TICKER_DATE_RE.match(ev_ticker)
                    if m:
                        et_date = _parse_kalshi_date(m.group(1))
                    sub_match = SUBTITLE_VS_RE.match((ev.get("sub_title") or "").strip())
                    if sub_match:
                        away_hint = sub_match.group(1).upper()
                        home_hint = sub_match.group(2).upper()

                    sides: list[dict[str, Any]] = []
                    for mkt in ev.get("markets") or []:
                        ticker = mkt.get("ticker") or ""
                        team_code = ticker.split("-")[-1] if "-" in ticker else None
                        yes_bid = _extract_price(mkt, "yes_bid_dollars", "yes_bid")
                        yes_ask = _extract_price(mkt, "yes_ask_dollars", "yes_ask")
                        last_px = _extract_price(mkt, "last_price_dollars", "last_price")
                        mid_px: float | None = None
                        if yes_bid is not None and yes_ask is not None and 0.0 < yes_bid <= yes_ask < 1.0:
                            mid_px = round((yes_bid + yes_ask) / 2.0, 4)

                        sides.append(
                            {
                                "ticker": ticker,
                                "team_code": team_code,
                                "team_label": mkt.get("yes_sub_title"),
                                "yes_bid": yes_bid,
                                "yes_ask": yes_ask,
                                "mid_price": mid_px,
                                "last_price": last_px,
                                "volume": _to_float(mkt.get("volume_fp") or mkt.get("volume")),
                                "volume_24h": _to_float(mkt.get("volume_24h_fp")),
                                "open_interest": _to_float(mkt.get("open_interest_fp")),
                            }
                        )

                    if not sides:
                        continue

                    games.append(
                        {
                            "event_ticker": ev_ticker,
                            "title": ev.get("title"),
                            "sub_title": ev.get("sub_title"),
                            "et_date": et_date,
                            "away_hint": away_hint or sides[0].get("team_code") or sides[0].get("team_label"),
                            "home_hint": home_hint or (sides[1].get("team_code") if len(sides) > 1 else None),
                            "sides": sides,
                        }
                    )

                cursor = data.get("cursor")
                if not cursor:
                    break
    except Exception as exc:
        msg = f"Kalshi fetch failed: {exc}"
        logger.warning(msg)
        errors.append(msg)

    return {
        "games": games,
        "meta": {
            "source": "kalshi",
            "count": len(games),
            "errors": errors,
        },
    }
