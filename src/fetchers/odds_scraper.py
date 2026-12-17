"""Public NBA odds page scraper (Yahoo Sports NBA Odds) with timeout and graceful fallback."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

YAHOO_NBA_ODDS_URL = "https://sports.yahoo.com/nba/odds/"
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0"}
SPREAD_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?|PK|EVEN)\b", re.IGNORECASE)
TOTAL_RE = re.compile(r"^([OU])\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
ML_RE = re.compile(r"^([+-]\d+|EVEN)\b", re.IGNORECASE)


def _parse_american(token: str | None) -> int | None:
    if not token:
        return None
    if token.upper() == "EVEN":
        return 100
    try:
        return int(token)
    except ValueError:
        return None


def _parse_yahoo_row(cells: list[str]) -> dict[str, Any] | None:
    if len(cells) < 4:
        return None

    team_parts = [p.strip() for p in cells[0].split("|") if p.strip()]
    if not team_parts:
        return None
    team_hint = team_parts[-1]

    spread_part = cells[1].split("|")[0].strip()
    total_part = cells[2].split("|")[0].strip()
    ml_part = cells[3].split("|")[0].strip()

    spread_val = None
    sm = SPREAD_RE.match(spread_part)
    if sm:
        tok = sm.group(1).upper()
        spread_val = 0.0 if tok in {"PK", "EVEN"} else float(tok)

    total_side = None
    total_line = None
    tm = TOTAL_RE.match(total_part)
    if tm:
        total_side = "over" if tm.group(1).upper() == "O" else "under"
        total_line = float(tm.group(2))

    ml_odds = None
    mm = ML_RE.match(ml_part)
    if mm:
        ml_odds = _parse_american(mm.group(1))

    if spread_val is None and total_line is None and ml_odds is None:
        return None

    return {
        "team_hint": team_hint,
        "spread": spread_val,
        "total_side": total_side,
        "total_line": total_line,
        "moneyline": ml_odds,
    }


def fetch_yahoo_odds(timeout: float = 10.0) -> dict[str, Any]:
    """Scrape public NBA odds tables from Yahoo Sports with strict timeout and fallback."""
    errors: list[str] = []
    games: list[dict[str, Any]] = []

    try:
        with httpx.Client(headers=DEFAULT_HEADERS, timeout=timeout, follow_redirects=True) as client:
            resp = client.get(YAHOO_NBA_ODDS_URL)
            resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "lxml")
        for table in soup.find_all("table"):
            rows = table.find_all("tr")
            if len(rows) != 3:
                continue
            header_text = rows[0].get_text(" ", strip=True)
            if "Spread" not in header_text or "Total" not in header_text:
                continue

            away_cells = [c.get_text(" | ", strip=True) for c in rows[1].find_all(["th", "td"])]
            home_cells = [c.get_text(" | ", strip=True) for c in rows[2].find_all(["th", "td"])]
            away = _parse_yahoo_row(away_cells)
            home = _parse_yahoo_row(home_cells)
            if away and home:
                games.append(
                    {
                        "source": "yahoo_sports_odds",
                        "et_date": None,
                        "away": away,
                        "home": home,
                    }
                )
    except Exception as exc:
        msg = f"Public odds scraper failed (graceful fallback): {exc}"
        logger.warning(msg)
        errors.append(msg)

    return {
        "games": games,
        "meta": {
            "source": "yahoo_odds_scraper",
            "count": len(games),
            "errors": errors,
        },
    }
