"""Build today's static NBA odds & prediction-market snapshot (public/data/today.json)."""

from __future__ import annotations

import hashlib
import json
import logging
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
from engine.devig import devig_power, evaluate_markets
from engine.model import fetch_team_schedule_history, predict_game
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
        "games": unified_games,
    }

    changed, content_hash = write_snapshot_if_changed(snapshot, OUTPUT_PATH, force=force)

    if changed:
        compressed = OUTPUT_PATH.read_text(encoding="utf-8")
        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        archive_name = f"{slate_date_et or 'unknown'}_{now_utc.strftime('%Y%m%dT%H%M%SZ')}.json"
        (SNAPSHOTS_DIR / archive_name).write_text(compressed, encoding="utf-8")

    history_stats = settle_snapshots(
        SNAPSHOTS_DIR,
        HISTORY_OUTPUT_PATH,
        fetch_missing_scores=True,
    )
    snapshot["history_sample_size"] = history_stats["sample_size"]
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
