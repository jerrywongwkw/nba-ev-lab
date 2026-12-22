"""Build today's static NBA odds & prediction-market snapshot (public/data/today.json)."""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from engine.backtest import settle_snapshots
from engine.devig import american_to_decimal, devig_power, evaluate_markets
from engine.model import fetch_team_schedule_history, predict_game
from engine.weekly_history import build_weekly_history, record_combos_to_ledger
from fetchers.espn import fetch_espn_games
from fetchers.kalshi import fetch_kalshi_nba
from fetchers.odds_scraper import fetch_yahoo_odds
from fetchers.polymarket import fetch_polymarket_nba

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("build_snapshot")

TEAMS_CONFIG_PATH = PROJECT_ROOT / "config" / "nba_teams.json"
OUTPUT_PATH = PROJECT_ROOT / "public" / "data" / "today.json"
HISTORY_OUTPUT_PATH = PROJECT_ROOT / "public" / "data" / "history_stats.json"
WEEKLY_HISTORY_PATH = PROJECT_ROOT / "public" / "data" / "weekly_history.json"
COMBO_LEDGER_PATH = PROJECT_ROOT / "data" / "combo_ledger.json"
SNAPSHOTS_DIR = PROJECT_ROOT / "data" / "snapshots"


class TeamResolver:
    """Resolve team IDs, abbreviations, and platform keywords to canonical NBA teams."""

    def __init__(self, config_path: Path = TEAMS_CONFIG_PATH) -> None:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        self.teams: list[dict[str, Any]] = raw["teams"]
        self.by_espn_id: dict[str, dict[str, Any]] = {}
        self.by_token: dict[str, dict[str, Any]] = {}

        for team in self.teams:
            self.by_espn_id[str(team["espn_id"])] = team
            tokens = [
                team["abbr"],
                team["espn_abbr"],
                team["full_name"],
                team["city"],
                team["team_name"],
                *team.get("polymarket_keywords", []),
                *team.get("kalshi_keywords", []),
            ]
            for tok in tokens:
                if tok:
                    self.by_token[str(tok).strip().lower()] = team

        self.attempts = 0
        self.matched = 0
        self.unmatched_tokens: list[str] = []

    def resolve(self, token: str | None = None, espn_id: str | None = None) -> dict[str, Any] | None:
        self.attempts += 1
        team = None
        if espn_id and str(espn_id) in self.by_espn_id:
            team = self.by_espn_id[str(espn_id)]
        elif token:
            norm = str(token).strip().lower()
            team = self.by_token.get(norm)
            if team is None:
                # Fallback: partial match on longer team keywords (e.g. "Los Angeles L")
                for key, candidate in self.by_token.items():
                    if len(key) >= 4 and (key in norm or norm in key):
                        team = candidate
                        break

        if team is not None:
            self.matched += 1
            return team

        self.unmatched_tokens.append(str(token or espn_id or ""))
        return None


def _index_polymarket(
    pm_games: list[dict[str, Any]], resolver: TeamResolver
) -> dict[tuple[str | None, str, str], dict[str, Any]]:
    index: dict[tuple[str | None, str, str], dict[str, Any]] = {}
    for g in pm_games:
        t1 = resolver.resolve(g.get("away_hint"))
        t2 = resolver.resolve(g.get("home_hint"))
        if not t1 or not t2:
            continue

        ml = g.get("moneyline") or {}
        outcome_prices: dict[str, float | None] = {}
        for out in ml.get("outcomes") or []:
            resolved = resolver.resolve(out.get("name"))
            if resolved:
                outcome_prices[resolved["abbr"]] = out.get("price")

        entry = {
            "event_id": g.get("event_id"),
            "slug": g.get("slug"),
            "team_probs": outcome_prices,
            "best_bid": ml.get("best_bid"),
            "best_ask": ml.get("best_ask"),
            "volume": ml.get("volume") or g.get("event_volume"),
            "liquidity": ml.get("liquidity"),
            "lines": g.get("lines", []),
        }
        et_date = g.get("et_date")
        index[(et_date, t1["abbr"], t2["abbr"])] = entry
        index[(et_date, t2["abbr"], t1["abbr"])] = entry
    return index


def _index_kalshi(
    kalshi_games: list[dict[str, Any]], resolver: TeamResolver
) -> dict[tuple[str | None, str, str], dict[str, Any]]:
    index: dict[tuple[str | None, str, str], dict[str, Any]] = {}
    for g in kalshi_games:
        t1 = resolver.resolve(g.get("away_hint"))
        t2 = resolver.resolve(g.get("home_hint"))
        if not t1 or not t2:
            continue

        side_map: dict[str, dict[str, Any]] = {}
        for side in g.get("sides") or []:
            resolved = resolver.resolve(side.get("team_code")) or resolver.resolve(side.get("team_label"))
            if resolved:
                side_map[resolved["abbr"]] = {
                    "ticker": side.get("ticker"),
                    "yes_bid": side.get("yes_bid"),
                    "yes_ask": side.get("yes_ask"),
                    "mid_price": side.get("mid_price"),
                    "last_price": side.get("last_price"),
                    "volume": side.get("volume"),
                    "volume_24h": side.get("volume_24h"),
                }

        entry = {
            "event_ticker": g.get("event_ticker"),
            "sides": side_map,
        }
        et_date = g.get("et_date")
        index[(et_date, t1["abbr"], t2["abbr"])] = entry
        index[(et_date, t2["abbr"], t1["abbr"])] = entry
    return index


def _index_cbs_odds(
    cbs_games: list[dict[str, Any]], resolver: TeamResolver
) -> dict[tuple[str | None, str, str], dict[str, Any]]:
    index: dict[tuple[str | None, str, str], dict[str, Any]] = {}
    for g in cbs_games:
        away_raw = g.get("away") or {}
        home_raw = g.get("home") or {}
        t_away = resolver.resolve(away_raw.get("team_hint"))
        t_home = resolver.resolve(home_raw.get("team_hint"))
        if not t_away or not t_home:
            continue

        entry = {
            "source": g.get("source"),
            "tipoff_label": g.get("tipoff_label"),
            "away": {k: v for k, v in away_raw.items() if k != "team_hint"},
            "home": {k: v for k, v in home_raw.items() if k != "team_hint"},
        }
        key = (g.get("et_date"), t_away["abbr"], t_home["abbr"])
        if key not in index:
            index[key] = entry
        undated_key = (None, t_away["abbr"], t_home["abbr"])
        if undated_key not in index:
            index[undated_key] = entry
    return index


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


def _decision_fingerprint(game: dict[str, Any]) -> dict[str, Any]:
    """Extract only decision-relevant fields (excludes volume/liquidity/open_interest/timestamps)."""
    markets = game.get("markets") or {}
    an = game.get("analytics") or {}
    pm = markets.get("polymarket") or {}
    kal = markets.get("kalshi") or {}
    yahoo = markets.get("yahoo_scraper") or {}
    injuries = game.get("injuries") or {}

    def _inj_sig(items: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return sorted(
            (str(i.get("player") or ""), str(i.get("status") or ""))
            for i in (items or [])
        )

    def _book_sig(b: dict[str, Any]) -> dict[str, Any]:
        return {
            "provider": b.get("provider"),
            "spread": b.get("spread"),
            "over_under": b.get("over_under"),
            "over_odds": b.get("over_odds"),
            "under_odds": b.get("under_odds"),
            "away_ml": b.get("away_ml"),
            "home_ml": b.get("home_ml"),
            "away_spread_odds": b.get("away_spread_odds"),
            "home_spread_odds": b.get("home_spread_odds"),
        }

    def _kal_side_sig(side: dict[str, Any] | None) -> dict[str, Any] | None:
        if not side:
            return None
        return {
            "yes_bid": side.get("yes_bid"),
            "yes_ask": side.get("yes_ask"),
            "mid_price": side.get("mid_price"),
            "last_price": side.get("last_price"),
        }

    return {
        "game_key": game.get("game_key"),
        "status": game.get("status"),
        "away_score": (game.get("away") or {}).get("score"),
        "home_score": (game.get("home") or {}).get("score"),
        "injuries": {
            "away": _inj_sig(injuries.get("away") or []),
            "home": _inj_sig(injuries.get("home") or []),
        },
        "espn_books": [_book_sig(b) for b in (markets.get("espn_books") or [])],
        "yahoo": {
            "away": yahoo.get("away"),
            "home": yahoo.get("home"),
        } if yahoo else None,
        "pm_prices": {
            "away_prob": pm.get("away_prob"),
            "home_prob": pm.get("home_prob"),
            "best_bid": pm.get("best_bid"),
            "best_ask": pm.get("best_ask"),
        } if pm else None,
        "kalshi_prices": {
            "away": _kal_side_sig(kal.get("away")),
            "home": _kal_side_sig(kal.get("home")),
        } if kal else None,
        "analytics": {
            "p_book_fair": an.get("p_book_fair"),
            "p_pm_fair": an.get("p_pm_fair"),
            "p_model_win": an.get("p_model_win"),
            "p_raw_win": an.get("p_raw_win"),
            "proj_margin": an.get("proj_margin"),
            "proj_total": an.get("proj_total"),
            "home_spread": an.get("home_spread"),
            "over_under": an.get("over_under"),
            "ev_vs_pm": an.get("ev_vs_pm"),
            "ev_vs_model": an.get("ev_vs_model"),
            "spread_analytics": an.get("spread_analytics"),
            "total_analytics": an.get("total_analytics"),
            "divergence_flag": an.get("divergence_flag"),
            "injury_risk_flag": an.get("injury_risk_flag"),
            "pm_low_liquidity": an.get("pm_low_liquidity"),
        },
    }


def compute_substantive_hash(snapshot: dict[str, Any]) -> str:
    """Compute SHA-256 over decision-relevant fields (floats rounded to 3 decimals).

    Excludes generated_at_utc, volume, liquidity, open_interest, and line_history timestamps
    so high-frequency market jitter does not trigger redundant writes/deploys.
    """
    games = sorted(snapshot.get("games") or [], key=lambda g: str(g.get("game_key") or ""))
    payload = _round_floats(
        {
            "slate_date_et": snapshot.get("slate_date_et"),
            "games": [_decision_fingerprint(g) for g in games],
            "recommended_combos": snapshot.get("recommended_combos"),
        },
        digits=3,
    )
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_snapshot_if_changed(
    snapshot: dict[str, Any],
    output_path: Path = OUTPUT_PATH,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Write snapshot JSON only if decision-relevant substantive content changed (or force=True)."""
    new_hash = compute_substantive_hash(snapshot)
    if not force and output_path.exists():
        try:
            existing = json.loads(output_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and compute_substantive_hash(existing) == new_hash:
                logger.info(
                    "Substantive content unchanged (SHA-256=%s); skipping overwrite of %s",
                    new_hash[:12],
                    output_path,
                )
                return False, new_hash
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read existing %s for hash check: %s", output_path, exc)

    compressed = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(compressed, encoding="utf-8")
    return True, new_hash


def _extract_point_from_game(game: dict[str, Any], ts: str) -> dict[str, Any]:
    analytics = game.get("analytics") or {}
    markets = game.get("markets") or {}
    books = markets.get("espn_books") or []
    primary_book = books[0] if books else {}

    p_book_away = (analytics.get("p_book_fair") or {}).get("away")
    if p_book_away is None and primary_book:
        dv = devig_power(primary_book.get("away_ml"), primary_book.get("home_ml"))
        p_book_away = dv["p_a"] if dv else None

    p_pm_away = (analytics.get("p_pm_fair") or {}).get("away")
    if p_pm_away is None:
        pm = markets.get("polymarket") or {}
        p_pm_away = pm.get("away_prob")

    home_spread = analytics.get("home_spread")
    if home_spread is None and primary_book:
        home_spread = primary_book.get("spread")

    over_under = analytics.get("over_under")
    if over_under is None and primary_book:
        over_under = primary_book.get("over_under")

    return {
        "ts": ts,
        "provider": analytics.get("provider") or primary_book.get("provider"),
        "book_away": round(float(p_book_away), 4) if p_book_away is not None else None,
        "pm_away": round(float(p_pm_away), 4) if p_pm_away is not None else None,
        "home_spread": float(home_spread) if home_spread is not None else None,
        "over_under": float(over_under) if over_under is not None else None,
    }


def _load_slate_snapshot_history(
    snapshots_dir: Path,
    slate_date_et: str | None,
) -> dict[str, list[dict[str, Any]]]:
    history_by_game: dict[str, list[dict[str, Any]]] = {}
    if not snapshots_dir.exists() or not slate_date_et:
        return history_by_game

    for fp in sorted(snapshots_dir.glob("*.json")):
        try:
            snap = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if snap.get("slate_date_et") != slate_date_et:
            continue
        ts = str(snap.get("generated_at_utc") or "")
        for g in snap.get("games") or []:
            gkey = g.get("game_key")
            if gkey:
                history_by_game.setdefault(gkey, []).append(_extract_point_from_game(g, ts))

    for gkey in history_by_game:
        history_by_game[gkey].sort(key=lambda pt: pt["ts"])
    return history_by_game


def _downsample_history(points: list[dict[str, Any]], max_points: int = 10) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    step = (len(points) - 1) / (max_points - 1)
    indices = sorted({round(i * step) for i in range(max_points)})
    return [points[idx] for idx in indices]


def _points_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (
        a.get("book_away") == b.get("book_away")
        and a.get("pm_away") == b.get("pm_away")
        and a.get("home_spread") == b.get("home_spread")
        and a.get("over_under") == b.get("over_under")
    )


def _build_line_movement(
    prior_points: list[dict[str, Any]],
    current_point: dict[str, Any],
    espn_books: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    # Filter prior points to the same provider when comparing lines to avoid cross-book false steam
    cur_provider = current_point.get("provider")
    same_provider_prior = [
        pt for pt in prior_points
        if not cur_provider or not pt.get("provider") or pt.get("provider") == cur_provider
    ]

    deduped: list[dict[str, Any]] = []
    for pt in same_provider_prior:
        if not deduped or not _points_equal(deduped[-1], pt):
            deduped.append(pt)
    if not deduped or not _points_equal(deduped[-1], current_point):
        deduped.append(current_point)

    line_history = _downsample_history(deduped, max_points=10)

    if len(deduped) >= 2:
        open_raw = deduped[0]
        open_source = "snapshot"
    else:
        primary = espn_books[0] if espn_books else {}
        same_open_provider = not cur_provider or not primary.get("provider") or primary.get("provider") == cur_provider
        open_ml = devig_power(primary.get("open_away_ml"), primary.get("open_home_ml")) if same_open_provider else None
        open_book_away = round(open_ml["p_a"], 4) if open_ml else current_point["book_away"]
        open_spread = (
            float(primary["open_spread"])
            if (same_open_provider and primary.get("open_spread") is not None)
            else current_point["home_spread"]
        )
        open_total = (
            float(primary["open_over_under"])
            if (same_open_provider and primary.get("open_over_under") is not None)
            else current_point["over_under"]
        )
        has_espn_open = same_open_provider and any(
            primary.get(k) is not None
            for k in ("open_spread", "open_over_under", "open_away_ml")
        )
        open_raw = {
            "book_away": open_book_away,
            "pm_away": current_point["pm_away"],
            "home_spread": open_spread,
            "over_under": open_total,
        }
        open_source = "espn_open" if has_espn_open else "current"

    def _diff(cur_v: float | None, open_v: float | None, digits: int = 4) -> float:
        if cur_v is None or open_v is None:
            return 0.0
        return round(float(cur_v) - float(open_v), digits)

    delta = {
        "book_away": _diff(current_point["book_away"], open_raw.get("book_away"), 4),
        "pm_away": _diff(current_point["pm_away"], open_raw.get("pm_away"), 4),
        "home_spread": _diff(current_point["home_spread"], open_raw.get("home_spread"), 2),
        "over_under": _diff(current_point["over_under"], open_raw.get("over_under"), 2),
    }

    steam_flag = "STEADY"
    if abs(delta["home_spread"]) >= 2.0:
        steam_flag = "SPREAD_STEAM"
    elif abs(delta["over_under"]) >= 2.5:
        steam_flag = "TOTAL_STEAM"
    elif abs(delta["pm_away"]) >= 0.035:
        steam_flag = "PM_STEAM"
    elif abs(delta["book_away"]) >= 0.035:
        steam_flag = "ML_STEAM"

    movement = {
        "open": {
            "book_away": open_raw.get("book_away"),
            "pm_away": open_raw.get("pm_away"),
            "home_spread": open_raw.get("home_spread"),
            "over_under": open_raw.get("over_under"),
            "source": open_source,
        },
        "current": {
            "book_away": current_point["book_away"],
            "pm_away": current_point["pm_away"],
            "home_spread": current_point["home_spread"],
            "over_under": current_point["over_under"],
        },
        "delta": delta,
        "steam_flag": steam_flag,
    }
    return movement, line_history


def _combo_kelly(ev: float, decimal_odds: float, *, multiplier: float, cap: float) -> float:
    if ev <= 0.0 or decimal_odds <= 1.0:
        return 0.0
    full_kelly = ev / (decimal_odds - 1.0)
    return round(min(cap, max(0.0, full_kelly * multiplier)), 6)


def _fmt_signed_line(val: float) -> str:
    return f"+{val:g}" if val > 0 else f"{val:g}"


def _extract_combo_legs(games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract eligible pre-game (SCHEDULED, high-liquidity) Spread & Total candidate legs."""
    legs: list[dict[str, Any]] = []
    for g in games:
        status = str(g.get("status") or "").upper()
        if "SCHEDULED" not in status:
            continue
        an = g.get("analytics") or {}
        if an.get("pm_low_liquidity"):
            continue

        game_key = str(g.get("game_key") or "")
        away_abbr = str((g.get("away") or {}).get("abbr") or "")
        home_abbr = str((g.get("home") or {}).get("abbr") or "")
        matchup = f"{away_abbr} @ {home_abbr}"
        mv = an.get("movement") or {}
        steam_flag = str(mv.get("steam_flag") or "STEADY")
        open_mv = mv.get("open") or {}

        # --- Spread candidate (best side between SPREAD_AWAY and SPREAD_HOME) ---
        sa = an.get("spread_analytics") or {}
        home_spread = sa.get("home_spread")
        if home_spread is not None:
            hs = float(home_spread)
            open_hs = open_mv.get("home_spread")
            ev_mod_map = sa.get("ev_spread_vs_model") or {}
            ev_pm_map = sa.get("ev_spread_vs_pm") or {}
            mod_probs = sa.get("model_probs") or {}
            pm_probs = sa.get("pm_probs") or {}

            spread_sides: list[dict[str, Any]] = []
            for side, team_abbr, line_val, open_val, am_odds, prob_key in (
                ("SPREAD_AWAY", away_abbr, -hs, (-float(open_hs) if open_hs is not None else None), sa.get("away_spread_odds"), "away_win"),
                ("SPREAD_HOME", home_abbr, hs, (float(open_hs) if open_hs is not None else None), sa.get("home_spread_odds"), "home_win"),
            ):
                dec = american_to_decimal(am_odds)
                if dec is None:
                    continue
                ev_mod = ev_mod_map.get(side)
                ev_pm = ev_pm_map.get(side)
                mod_pw = mod_probs.get(prob_key)
                mod_pp = mod_probs.get("push", 0.0)
                pm_pw = pm_probs.get(prob_key)
                pm_pp = pm_probs.get("push", 0.0)

                dual_pos = (ev_mod is not None and ev_mod > 0.0) and (ev_pm is not None and ev_pm > 0.0)
                # Choose consistent (p_win, p_push, ev) reference
                if dual_pos:
                    if ev_mod <= ev_pm and mod_pw is not None:
                        p_win, p_push, ref_ev = float(mod_pw), float(mod_pp), float(ev_mod)
                    elif pm_pw is not None:
                        p_win, p_push, ref_ev = float(pm_pw), float(pm_pp), float(ev_pm)
                    else:
                        continue
                elif ev_mod is not None and ev_mod > 0.0 and mod_pw is not None:
                    p_win, p_push, ref_ev = float(mod_pw), float(mod_pp), float(ev_mod)
                elif ev_pm is not None and ev_pm > 0.0 and pm_pw is not None:
                    p_win, p_push, ref_ev = float(pm_pw), float(pm_pp), float(ev_pm)
                else:
                    # Non-positive: pick higher EV (closer to 0) for watchlist ordering
                    opts = []
                    if ev_mod is not None and mod_pw is not None:
                        opts.append((float(ev_mod), float(mod_pw), float(mod_pp)))
                    if ev_pm is not None and pm_pw is not None:
                        opts.append((float(ev_pm), float(pm_pw), float(pm_pp)))
                    if not opts:
                        continue
                    ref_ev, p_win, p_push = max(opts, key=lambda x: x[0])

                is_int = abs(line_val - round(line_val)) < 1e-6
                spread_sides.append(
                    {
                        "game_key": game_key,
                        "matchup": matchup,
                        "market_type": "SPREAD",
                        "side": side,
                        "pick_label": f"{team_abbr} {_fmt_signed_line(line_val)}",
                        "line": round(line_val, 2),
                        "open_line": round(open_val, 2) if open_val is not None else None,
                        "is_integer_line": is_int,
                        "american_odds": am_odds,
                        "decimal_odds": round(float(dec), 4),
                        "p_win": round(p_win, 6),
                        "p_push": round(p_push, 6),
                        "ev": round(p_win * float(dec) + p_push - 1.0, 6),
                        "ev_vs_model": round(float(ev_mod), 6) if ev_mod is not None else None,
                        "ev_vs_pm": round(float(ev_pm), 6) if ev_pm is not None else None,
                        "steam_flag": steam_flag,
                        "dual_track_positive": dual_pos,
                    }
                )
            if spread_sides:
                spread_sides.sort(key=lambda x: (x["dual_track_positive"], x["ev"]), reverse=True)
                legs.append(spread_sides[0])

        # --- Total candidate (best side between TOTAL_OVER and TOTAL_UNDER) ---
        ta = an.get("total_analytics") or {}
        over_under = ta.get("over_under")
        if over_under is not None:
            ou = float(over_under)
            open_ou = open_mv.get("over_under")
            ev_tot_map = ta.get("ev_total_vs_model") or {}
            tot_probs = ta.get("model_probs") or {}

            total_sides: list[dict[str, Any]] = []
            for side, label_prefix, am_odds, prob_key in (
                ("TOTAL_OVER", "Over", ta.get("over_odds"), "over_win"),
                ("TOTAL_UNDER", "Under", ta.get("under_odds"), "under_win"),
            ):
                dec = american_to_decimal(am_odds)
                ev_mod = ev_tot_map.get(side)
                p_win = tot_probs.get(prob_key)
                p_push = tot_probs.get("push", 0.0)
                if dec is None or ev_mod is None or p_win is None:
                    continue
                is_int = abs(ou - round(ou)) < 1e-6
                total_sides.append(
                    {
                        "game_key": game_key,
                        "matchup": matchup,
                        "market_type": "TOTAL",
                        "side": side,
                        "pick_label": f"{label_prefix} {ou:g}",
                        "line": round(ou, 2),
                        "open_line": round(float(open_ou), 2) if open_ou is not None else None,
                        "is_integer_line": is_int,
                        "american_odds": am_odds,
                        "decimal_odds": round(float(dec), 4),
                        "p_win": round(float(p_win), 6),
                        "p_push": round(float(p_push), 6),
                        "ev": round(float(p_win) * float(dec) + float(p_push) - 1.0, 6),
                        "ev_vs_model": round(float(ev_mod), 6),
                        "ev_vs_pm": None,
                        "steam_flag": steam_flag,
                        "dual_track_positive": False,
                    }
                )
            if total_sides:
                total_sides.sort(key=lambda x: x["ev"], reverse=True)
                legs.append(total_sides[0])

    return legs


def _make_combo_item(
    combo_type: str,
    legs: list[dict[str, Any]],
    *,
    kelly_mult: float,
    kelly_cap: float,
    ev_qualified: bool = True,
) -> dict[str, Any]:
    combo_odds = round(math.prod(leg["decimal_odds"] for leg in legs), 4)
    expected_mult = math.prod(leg["p_win"] * leg["decimal_odds"] + leg["p_push"] for leg in legs)
    ev_combo = round(expected_mult - 1.0, 6)
    has_integer = any(leg["is_integer_line"] for leg in legs)
    dual_count = sum(1 for leg in legs if leg["dual_track_positive"])
    stake = _combo_kelly(ev_combo, combo_odds, multiplier=kelly_mult, cap=kelly_cap) if ev_qualified else 0.0

    return {
        "combo_type": combo_type,
        "ev_qualified": ev_qualified,
        "legs": legs,
        "decimal_odds": combo_odds,
        "ev_combo": ev_combo,
        "kelly_stake": stake,
        "has_integer_line": has_integer,
        "dual_track_positive": dual_count == len(legs) and len(legs) > 0,
        "dual_track_count": dual_count,
    }


def build_recommended_combos(
    games: list[dict[str, Any]],
    *,
    post_calibration_sample_size: int = 0,
) -> dict[str, Any]:
    """Build cross-game Spread/Total single & parlay recommendations with push-aware EV."""
    all_legs = _extract_combo_legs(games)
    pos_legs = [leg for leg in all_legs if leg["ev"] > 0.0]

    spread_pos = sorted(
        [leg for leg in pos_legs if leg["market_type"] == "SPREAD"],
        key=lambda x: (x["dual_track_positive"], x["ev"]),
        reverse=True,
    )
    total_pos = sorted(
        [leg for leg in pos_legs if leg["market_type"] == "TOTAL"],
        key=lambda x: (x["dual_track_positive"], x["ev"]),
        reverse=True,
    )

    singles_spread = [
        _make_combo_item("SINGLE_SPREAD", [leg], kelly_mult=0.25, kelly_cap=0.025)
        for leg in spread_pos[:3]
    ]
    singles_total = [
        _make_combo_item("SINGLE_TOTAL", [leg], kelly_mult=0.25, kelly_cap=0.025)
        for leg in total_pos[:3]
    ]

    # Pick at most ONE best +EV leg per game_key for parlays (strictly no SGP / duplicate game_key)
    best_leg_by_game: dict[str, dict[str, Any]] = {}
    for leg in sorted(pos_legs, key=lambda x: (not x["is_integer_line"], x["dual_track_positive"], x["ev"]), reverse=True):
        gk = leg["game_key"]
        if gk not in best_leg_by_game:
            best_leg_by_game[gk] = leg
    parlay_pool = list(best_leg_by_game.values())

    parlays_2_all: list[dict[str, Any]] = []
    for leg_a, leg_b in itertools.combinations(parlay_pool, 2):
        item = _make_combo_item("PARLAY_2", [leg_a, leg_b], kelly_mult=0.125, kelly_cap=0.01)
        if item["ev_combo"] > 0.0:
            parlays_2_all.append(item)
    parlays_2_all.sort(
        key=lambda c: (not c["has_integer_line"], c["dual_track_count"], c["ev_combo"]),
        reverse=True,
    )
    parlays_2 = parlays_2_all[:2]

    parlays_3: list[dict[str, Any]] = []
    if len(parlay_pool) >= 3:
        parlays_3_all: list[dict[str, Any]] = []
        for combo_legs in itertools.combinations(parlay_pool, 3):
            item = _make_combo_item("PARLAY_3", list(combo_legs), kelly_mult=0.125, kelly_cap=0.0075)
            if item["ev_combo"] > 0.0:
                parlays_3_all.append(item)
        parlays_3_all.sort(
            key=lambda c: (not c["has_integer_line"], c["dual_track_count"], c["ev_combo"]),
            reverse=True,
        )
        parlays_3 = parlays_3_all[:1]

    watchlist: list[dict[str, Any]] = []
    if not singles_spread and not singles_total:
        closest = sorted(all_legs, key=lambda x: x["ev"], reverse=True)[:3]
        watchlist = [
            _make_combo_item(
                "SINGLE_SPREAD" if leg["market_type"] == "SPREAD" else "SINGLE_TOTAL",
                [leg],
                kelly_mult=0.25,
                kelly_cap=0.025,
                ev_qualified=False,
            )
            for leg in closest
        ]

    return {
        "singles_spread": singles_spread,
        "singles_total": singles_total,
        "parlays_2": parlays_2,
        "parlays_3": parlays_3,
        "watchlist": watchlist,
        "meta": {
            "policy": "independent_cross_game_only",
            "positive_ev_leg_count": len(pos_legs),
            "positive_ev_game_count": len(best_leg_by_game),
            "post_calibration_sample_size": post_calibration_sample_size,
            "small_sample_notice": "模擬研究用途；Spread/Total 校準後樣本尚小",
        },
    }


def build_snapshot(*, force: bool = False) -> dict[str, Any]:
    """Fetch all sources concurrently, align by canonical team & ET date, and write today.json."""
    resolver = TeamResolver()

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_espn = pool.submit(fetch_espn_games)
        f_pm = pool.submit(fetch_polymarket_nba)
        f_kalshi = pool.submit(fetch_kalshi_nba)
        f_yahoo = pool.submit(fetch_yahoo_odds)

        espn_res = f_espn.result()
        pm_res = f_pm.result()
        kalshi_res = f_kalshi.result()
        yahoo_res = f_yahoo.result()

    pm_idx = _index_polymarket(pm_res["games"], resolver)
    kalshi_idx = _index_kalshi(kalshi_res["games"], resolver)
    yahoo_idx = _index_cbs_odds(yahoo_res["games"], resolver)

    # Pre-fetch team schedule histories concurrently for baseline model
    team_ids = {
        str(g[side].get("espn_id"))
        for g in espn_res["games"]
        for side in ("away", "home")
        if g.get(side, {}).get("espn_id")
    }
    schedule_cache: dict[str, list[dict[str, Any]]] = {}
    if team_ids:
        with ThreadPoolExecutor(max_workers=6) as sched_pool:
            fut_map = {tid: sched_pool.submit(fetch_team_schedule_history, tid) for tid in team_ids}
            for tid, fut in fut_map.items():
                schedule_cache[tid] = fut.result()

    now_utc = datetime.now(timezone.utc)
    now_utc_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    slate_date_et = espn_res["meta"].get("target_date_et")
    prior_history_map = _load_slate_snapshot_history(SNAPSHOTS_DIR, slate_date_et)

    pm_matched = 0
    kalshi_matched = 0
    yahoo_matched = 0
    unified_games: list[dict[str, Any]] = []

    for g in espn_res["games"]:
        away_raw = g["away"]
        home_raw = g["home"]
        away_team = resolver.resolve(away_raw.get("espn_abbr"), espn_id=away_raw.get("espn_id"))
        home_team = resolver.resolve(home_raw.get("espn_abbr"), espn_id=home_raw.get("espn_id"))
        if not away_team or not home_team:
            logger.warning("Skipping ESPN game %s: unresolved team", g.get("espn_event_id"))
            continue

        et_date = g.get("et_date")
        key = (et_date, away_team["abbr"], home_team["abbr"])

        pm_raw = pm_idx.get(key)
        pm_match = None
        if pm_raw:
            pm_matched += 1
            probs = pm_raw.get("team_probs") or {}
            pm_match = {
                "event_id": pm_raw["event_id"],
                "slug": pm_raw["slug"],
                "away_prob": probs.get(away_team["abbr"]),
                "home_prob": probs.get(home_team["abbr"]),
                "best_bid": pm_raw["best_bid"],
                "best_ask": pm_raw["best_ask"],
                "volume": pm_raw["volume"],
                "liquidity": pm_raw["liquidity"],
                "lines": pm_raw["lines"],
            }

        kalshi_raw = kalshi_idx.get(key)
        kalshi_match = None
        if kalshi_raw:
            kalshi_matched += 1
            sides = kalshi_raw.get("sides") or {}
            kalshi_match = {
                "event_ticker": kalshi_raw["event_ticker"],
                "away": sides.get(away_team["abbr"]),
                "home": sides.get(home_team["abbr"]),
            }

        yahoo_match = yahoo_idx.get(key) or yahoo_idx.get((None, away_team["abbr"], home_team["abbr"]))
        if yahoo_match:
            yahoo_matched += 1

        game_entry = {
            "game_key": f"{et_date}_{away_team['abbr']}_{home_team['abbr']}",
            "espn_event_id": g["espn_event_id"],
            "et_date": et_date,
            "start_time_utc": g["start_time_utc"],
            "status": g["status"],
            "status_detail": g["status_detail"],
            "venue": g.get("venue"),
            "away": {
                "abbr": away_team["abbr"],
                "espn_id": away_team["espn_id"],
                "full_name": away_team["full_name"],
                "record": away_raw.get("record"),
                "score": away_raw.get("score"),
            },
            "home": {
                "abbr": home_team["abbr"],
                "espn_id": home_team["espn_id"],
                "full_name": home_team["full_name"],
                "record": home_raw.get("record"),
                "score": home_raw.get("score"),
            },
            "markets": {
                "espn_books": g.get("odds", []),
                "yahoo_scraper": yahoo_match,
                "polymarket": pm_match,
                "kalshi": kalshi_match,
            },
            "injuries": g.get("injuries", {"away": [], "home": []}),
        }

        pre_eval = evaluate_markets(game_entry["markets"])
        market_prior = (
            pre_eval["p_pm_fair"]
            if (pre_eval["p_pm_fair"] and not pre_eval["pm_low_liquidity"])
            else pre_eval["p_book_fair"]
        )
        model_out = predict_game(
            game_entry,
            schedule_cache=schedule_cache,
            market_prior=market_prior,
            model_weight=0.30,
        )
        market_eval = evaluate_markets(game_entry["markets"], model_probs=model_out)
        game_entry["analytics"] = {
            "provider": market_eval["provider"],
            "away_ml": market_eval["away_ml"],
            "home_ml": market_eval["home_ml"],
            "p_book_fair": market_eval["p_book_fair"],
            "p_pm_fair": market_eval["p_pm_fair"],
            "p_raw_win": model_out["p_raw_win"],
            "p_model_win": model_out["p_model_win"],
            "calibrated_with_market": model_out["calibrated_with_market"],
            "proj_margin": model_out["proj_margin"],
            "raw_proj_total": model_out["raw_proj_total"],
            "proj_total": model_out["proj_total"],
            "home_spread": model_out["home_spread"],
            "over_under": model_out["over_under"],
            "p_model_away_spread": model_out["p_model_away_spread"],
            "p_model_home_spread": model_out["p_model_home_spread"],
            "injury_risk_flag": model_out["injury_risk_flag"],
            "ev_vs_pm": market_eval["ev_vs_pm"],
            "ev_vs_model": market_eval["ev_vs_model"],
            "spread_analytics": market_eval["spread_analytics"],
            "total_analytics": market_eval["total_analytics"],
            "best_market": market_eval["best_market"],
            "best_ev": market_eval["best_ev"],
            "kelly_quarter": market_eval["kelly_quarter"],
            "divergence_flag": market_eval["divergence_flag"],
            "market_divergence": market_eval["market_divergence"],
            "pm_total_volume": market_eval["pm_total_volume"],
            "pm_low_liquidity": market_eval["pm_low_liquidity"],
            "ev_candidates": market_eval["ev_candidates"],
            "features": model_out["features"],
        }
        cur_point = _extract_point_from_game(game_entry, now_utc_iso)
        movement, line_history = _build_line_movement(
            prior_history_map.get(game_entry["game_key"], []),
            cur_point,
            game_entry["markets"].get("espn_books") or [],
        )
        game_entry["analytics"]["movement"] = movement
        game_entry["analytics"]["line_history"] = line_history
        unified_games.append(game_entry)

    history_stats = settle_snapshots(
        SNAPSHOTS_DIR,
        HISTORY_OUTPUT_PATH,
        fetch_missing_scores=True,
    )
    post_cal_n = int((history_stats.get("post_calibration") or {}).get("sample_size") or 0)
    recommended_combos = build_recommended_combos(
        unified_games,
        post_calibration_sample_size=post_cal_n,
    )

    rate = round(resolver.matched / resolver.attempts, 4) if resolver.attempts else 0.0
    snapshot = {
        "generated_at_utc": now_utc_iso,
        "slate_date_et": slate_date_et,
        "meta": {
            "sources": {
                "espn": espn_res["meta"],
                "polymarket": pm_res["meta"],
                "kalshi": kalshi_res["meta"],
                "odds_scraper": yahoo_res["meta"],
            },
            "matching": {
                "espn_games": len(unified_games),
                "polymarket_matched": pm_matched,
                "kalshi_matched": kalshi_matched,
                "yahoo_scraper_matched": yahoo_matched,
                "team_resolution_attempts": resolver.attempts,
                "team_resolution_matched": resolver.matched,
                "team_resolution_rate": rate,
                "unmatched_tokens": sorted(set(resolver.unmatched_tokens)),
            },
        },
        "recommended_combos": recommended_combos,
        "games": unified_games,
    }

    changed, content_hash = write_snapshot_if_changed(snapshot, OUTPUT_PATH, force=force)

    if changed:
        compressed = OUTPUT_PATH.read_text(encoding="utf-8")
        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        archive_name = f"{slate_date_et or 'unknown'}_{now_utc.strftime('%Y%m%dT%H%M%SZ')}.json"
        (SNAPSHOTS_DIR / archive_name).write_text(compressed, encoding="utf-8")
        if any(g.get("status") == "STATUS_FINAL" for g in unified_games):
            history_stats = settle_snapshots(
                SNAPSHOTS_DIR,
                HISTORY_OUTPUT_PATH,
                fetch_missing_scores=True,
            )

    record_combos_to_ledger(
        recommended_combos,
        COMBO_LEDGER_PATH,
        now_utc_iso,
        slate_date_et,
        unified_games,
    )
    weekly = build_weekly_history(
        SNAPSHOTS_DIR,
        WEEKLY_HISTORY_PATH,
        ledger_path=COMBO_LEDGER_PATH,
        fetch_missing_scores=True,
        now_utc=now_utc,
    )

    snapshot["history_sample_size"] = history_stats["sample_size"]
    snapshot["weekly_changed"] = bool(weekly.get("_changed"))
    snapshot["weekly_sha256"] = weekly.get("_sha256", "")
    snapshot["content_changed"] = changed
    snapshot["content_sha256"] = content_hash
    return snapshot


if __name__ == "__main__":
    snap = build_snapshot(force="--force" in sys.argv[1:])
    m = snap["meta"]
    print(
        f"Snapshot {'updated' if snap.get('content_changed') else 'unchanged (skipped write)'} at "
        f"{OUTPUT_PATH} ({OUTPUT_PATH.stat().st_size} bytes) | "
        f"SHA256={snap.get('content_sha256', '')[:12]} | Slate ET: {snap['slate_date_et']}"
    )
    for src, sm in m["sources"].items():
        print(f"  {src}: count={sm['count']}, errors={len(sm['errors'])}")
    mt = m["matching"]
    print(
        f"  matching: espn={mt['espn_games']}, pm={mt['polymarket_matched']}, "
        f"kalshi={mt['kalshi_matched']}, yahoo={mt['yahoo_scraper_matched']}, "
        f"team_rate={mt['team_resolution_matched']}/{mt['team_resolution_attempts']} ({mt['team_resolution_rate']:.1%})"
    )
    for g in snap["games"]:
        a = g["analytics"]
        sa = a.get("spread_analytics") or {}
        ta = a.get("total_analytics") or {}
        mv = a.get("movement") or {}
        print(
            f"  {g['game_key']}: ml_ev_pm={a['ev_vs_pm']['best']} | "
            f"spread_ev_pm={(sa.get('ev_spread_vs_pm') or {}).get('best')} "
            f"spread_ev_mod={(sa.get('ev_spread_vs_model') or {}).get('best')} | "
            f"total_ev_mod={(ta.get('ev_total_vs_model') or {}).get('best')} | "
            f"move_spread={(mv.get('open') or {}).get('home_spread')}->{(mv.get('current') or {}).get('home_spread')} "
            f"(d={(mv.get('delta') or {}).get('home_spread')}) [{mv.get('steam_flag')}]"
        )
    rc = snap.get("recommended_combos") or {}
    print(
        f"  combos: singles_spread={len(rc.get('singles_spread', []))}, "
        f"singles_total={len(rc.get('singles_total', []))}, "
        f"parlays_2={len(rc.get('parlays_2', []))}, "
        f"parlays_3={len(rc.get('parlays_3', []))}, "
        f"watchlist={len(rc.get('watchlist', []))}"
    )
    print(
        f"  weekly_history: {'updated' if snap.get('weekly_changed') else 'unchanged (skipped write)'} | "
        f"SHA256={snap.get('weekly_sha256', '')[:12]}"
    )
