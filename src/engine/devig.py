"""Odds de-vigging, prediction-market fusion, EV, and fractional Kelly calculations."""

from __future__ import annotations

import math
from typing import Any


def _is_valid_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def american_to_decimal(odds: float | int | None, *, strict: bool = False) -> float | None:
    """Convert American odds (e.g., -110, +150) to decimal odds (> 1.0)."""
    if not _is_valid_number(odds):
        if strict:
            raise ValueError(f"Invalid American odds: {odds!r}")
        return None
    val = float(odds)
    if -100.0 < val < 100.0:
        if strict:
            raise ValueError(f"American odds cannot be in (-100, 100): {odds!r}")
        return None
    if val >= 100.0:
        return round(1.0 + (val / 100.0), 6)
    return round(1.0 + (100.0 / abs(val)), 6)


def decimal_to_american(decimal_odds: float | int | None, *, strict: bool = False) -> float | None:
    """Convert decimal odds (> 1.0) to American odds."""
    if not _is_valid_number(decimal_odds):
        if strict:
            raise ValueError(f"Invalid decimal odds: {decimal_odds!r}")
        return None
    dec = float(decimal_odds)
    if dec <= 1.0:
        if strict:
            raise ValueError(f"Decimal odds must be > 1.0, got {decimal_odds!r}")
        return None
    if dec >= 2.0:
        return round((dec - 1.0) * 100.0, 2)
    return round(-100.0 / (dec - 1.0), 2)


def _to_decimal(odds: float | int | None, odds_format: str = "american") -> float | None:
    if odds_format == "american":
        return american_to_decimal(odds)
    if odds_format == "decimal":
        if not _is_valid_number(odds) or float(odds) <= 1.0:
            return None
        return float(odds)
    raise ValueError(f"Unsupported odds_format: {odds_format!r}")


def devig_multiplicative(
    odds_a: float | int | None,
    odds_b: float | int | None,
    *,
    odds_format: str = "american",
) -> dict[str, float] | None:
    """Remove vig proportionally (multiplicative method) for a two-way market."""
    dec_a = _to_decimal(odds_a, odds_format)
    dec_b = _to_decimal(odds_b, odds_format)
    if dec_a is None or dec_b is None:
        return None

    imp_a = 1.0 / dec_a
    imp_b = 1.0 / dec_b
    overround = imp_a + imp_b
    if overround <= 0.0:
        return None

    p_a = imp_a / overround
    p_b = 1.0 - p_a
    return {
        "p_a": round(p_a, 6),
        "p_b": round(p_b, 6),
        "vig": round(overround - 1.0, 6),
        "overround": round(overround, 6),
    }


def devig_power(
    odds_a: float | int | None,
    odds_b: float | int | None,
    *,
    odds_format: str = "american",
) -> dict[str, float] | None:
    """Remove vig using the Power method: solve imp_a**k + imp_b**k = 1."""
    dec_a = _to_decimal(odds_a, odds_format)
    dec_b = _to_decimal(odds_b, odds_format)
    if dec_a is None or dec_b is None:
        return None

    imp_a = 1.0 / dec_a
    imp_b = 1.0 / dec_b
    overround = imp_a + imp_b
    if overround <= 0.0:
        return None

    if abs(overround - 1.0) < 1e-12:
        return {
            "p_a": round(imp_a, 6),
            "p_b": round(1.0 - imp_a, 6),
            "k": 1.0,
            "vig": 0.0,
        }

    # Bisection for k where f(k) = imp_a^k + imp_b^k - 1 = 0 (strictly decreasing in k)
    lo, hi = (1.0, 30.0) if overround > 1.0 else (0.01, 1.0)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        val = (imp_a**mid) + (imp_b**mid) - 1.0
        if abs(val) < 1e-12:
            lo = hi = mid
            break
        if val > 0.0:
            lo = mid
        else:
            hi = mid

    k = 0.5 * (lo + hi)
    raw_a = imp_a**k
    raw_b = imp_b**k
    norm = raw_a + raw_b
    p_a = raw_a / norm
    p_b = 1.0 - p_a
    return {
        "p_a": round(p_a, 6),
        "p_b": round(p_b, 6),
        "k": round(k, 6),
        "vig": round(overround - 1.0, 6),
    }


def _normalize_pair(p_away: float | None, p_home: float | None) -> tuple[float, float] | None:
    if not (_is_valid_number(p_away) and _is_valid_number(p_home)):
        return None
    a = float(p_away)
    h = float(p_home)
    if a <= 0.0 or h <= 0.0:
        return None
    total = a + h
    if total <= 0.0:
        return None
    a_norm = a / total
    return (a_norm, 1.0 - a_norm)


def fuse_prediction_markets(
    polymarket: dict[str, Any] | None,
    kalshi: dict[str, Any] | None,
    *,
    min_volume: float = 5000.0,
    max_spread: float = 0.06,
) -> dict[str, Any]:
    """Fuse Polymarket and Kalshi mid-prices using liquidity/spread weighting."""
    components: list[dict[str, Any]] = []

    if polymarket:
        pair = _normalize_pair(polymarket.get("away_prob"), polymarket.get("home_prob"))
        vol = float(polymarket.get("volume") or 0.0)
        bid = polymarket.get("best_bid")
        ask = polymarket.get("best_ask")
        spread = (float(ask) - float(bid)) if (_is_valid_number(bid) and _is_valid_number(ask)) else 0.02
        if pair is not None:
            is_low = vol < min_volume or spread > max_spread
            weight = max(vol, 1.0) * (0.15 if is_low else 1.0)
            components.append(
                {
                    "venue": "polymarket",
                    "away": pair[0],
                    "home": pair[1],
                    "volume": round(vol, 2),
                    "spread": round(max(spread, 0.0), 4),
                    "low_liquidity": is_low,
                    "weight": weight,
                }
            )

    if kalshi:
        away_side = kalshi.get("away") or {}
        home_side = kalshi.get("home") or {}
        away_px = away_side.get("mid_price") if away_side.get("mid_price") is not None else away_side.get("last_price")
        home_px = home_side.get("mid_price") if home_side.get("mid_price") is not None else home_side.get("last_price")
        pair = _normalize_pair(away_px, home_px)
        vol = float(away_side.get("volume") or 0.0) + float(home_side.get("volume") or 0.0)
        spreads = []
        for side in (away_side, home_side):
            b, a = side.get("yes_bid"), side.get("yes_ask")
            if _is_valid_number(b) and _is_valid_number(a):
                spreads.append(max(0.0, float(a) - float(b)))
        avg_spread = (sum(spreads) / len(spreads)) if spreads else 0.05
        if pair is not None:
            is_low = vol < min_volume or avg_spread > max_spread
            weight = max(vol, 1.0) * (0.15 if is_low else 1.0)
            components.append(
                {
                    "venue": "kalshi",
                    "away": pair[0],
                    "home": pair[1],
                    "volume": round(vol, 2),
                    "spread": round(avg_spread, 4),
                    "low_liquidity": is_low,
                    "weight": weight,
                }
            )

    if not components:
        return {
            "p_pm_fair": None,
            "total_volume": 0.0,
            "low_liquidity": True,
            "venues": [],
        }

    total_w = sum(c["weight"] for c in components)
    p_away = sum(c["away"] * c["weight"] for c in components) / total_w
    p_home = 1.0 - p_away
    total_vol = sum(c["volume"] for c in components)
    all_low = all(c["low_liquidity"] for c in components) or total_vol < min_volume

    return {
        "p_pm_fair": {"away": round(p_away, 6), "home": round(p_home, 6)},
        "total_volume": round(total_vol, 2),
        "low_liquidity": all_low,
        "venues": [
            {
                "venue": c["venue"],
                "away": round(c["away"], 6),
                "home": round(c["home"], 6),
                "volume": c["volume"],
                "spread": c["spread"],
                "low_liquidity": c["low_liquidity"],
            }
            for c in components
        ],
    }


def compute_expected_value(p_ref: float | None, decimal_odds: float | None) -> float | None:
    """Compute expected value per unit stake: EV = (p_ref * decimal_odds) - 1."""
    if not (_is_valid_number(p_ref) and _is_valid_number(decimal_odds)):
        return None
    p = float(p_ref)
    dec = float(decimal_odds)
    if not (0.0 < p < 1.0) or dec <= 1.0:
        return None
    return round((p * dec) - 1.0, 6)


def compute_kelly_fraction(
    p_ref: float | None,
    decimal_odds: float | None,
    *,
    multiplier: float = 0.25,
    max_fraction: float = 0.10,
) -> float:
    """Compute fractional Kelly stake (default 1/4 Kelly). Returns 0.0 for negative/invalid EV."""
    ev = compute_expected_value(p_ref, decimal_odds)
    if ev is None or ev <= 0.0:
        return 0.0
    b = float(decimal_odds) - 1.0
    if b <= 0.0:
        return 0.0
    full_kelly = ev / b
    return round(min(max_fraction, max(0.0, full_kelly * multiplier)), 6)


def _select_book_lines(markets: dict[str, Any]) -> dict[str, Any]:
    books = markets.get("espn_books") or []
    yahoo = markets.get("yahoo_scraper") or {}
    primary = books[0] if books else {}

    away_ml = primary.get("away_ml") or (yahoo.get("away") or {}).get("moneyline")
    home_ml = primary.get("home_ml") or (yahoo.get("home") or {}).get("moneyline")
    spread_home = primary.get("spread")
    if spread_home is None and (yahoo.get("home") or {}).get("spread") is not None:
        spread_home = (yahoo.get("home") or {}).get("spread")

    return {
        "provider": primary.get("provider") or yahoo.get("source"),
        "away_ml": away_ml,
        "home_ml": home_ml,
        "home_spread": spread_home,
        "away_spread_odds": primary.get("away_spread_odds"),
        "home_spread_odds": primary.get("home_spread_odds"),
        "over_under": primary.get("over_under") or (yahoo.get("away") or {}).get("total_line"),
        "over_odds": primary.get("over_odds"),
        "under_odds": primary.get("under_odds"),
    }


def _compute_ml_ev_block(
    probs: dict[str, float] | None,
    away_ml: float | int | None,
    home_ml: float | int | None,
) -> dict[str, Any]:
    """Compute ML EV and 1/4 Kelly for away/home sides given a fair probability pair."""
    if not probs:
        return {
            "away": None,
            "home": None,
            "best": None,
            "best_side": None,
            "best_market": None,
            "kelly_quarter": 0.0,
        }
    dec_away = american_to_decimal(away_ml)
    dec_home = american_to_decimal(home_ml)
    ev_away = compute_expected_value(probs.get("away"), dec_away)
    ev_home = compute_expected_value(probs.get("home"), dec_home)

    options = []
    if ev_away is not None:
        options.append(("away", "ML_AWAY", ev_away, compute_kelly_fraction(probs.get("away"), dec_away)))
    if ev_home is not None:
        options.append(("home", "ML_HOME", ev_home, compute_kelly_fraction(probs.get("home"), dec_home)))

    if not options:
        return {
            "away": None,
            "home": None,
            "best": None,
            "best_side": None,
            "best_market": None,
            "kelly_quarter": 0.0,
        }
    best_side, best_mkt, best_ev, best_kelly = max(options, key=lambda x: x[2])
    return {
        "away": ev_away,
        "home": ev_home,
        "best": best_ev,
        "best_side": best_side,
        "best_market": best_mkt,
        "kelly_quarter": best_kelly,
    }


def evaluate_markets(
    markets: dict[str, Any],
    *,
    model_probs: dict[str, Any] | None = None,
    divergence_threshold: float = 0.035,
) -> dict[str, Any]:
    """Compute bookmaker de-vig, PM fusion, divergence signals, ev_vs_pm, and ev_vs_model."""
    lines = _select_book_lines(markets)
    ml_mult = devig_multiplicative(lines["away_ml"], lines["home_ml"])
    ml_power = devig_power(lines["away_ml"], lines["home_ml"])
    p_book_fair = (
        {"away": ml_power["p_a"], "home": ml_power["p_b"], "vig": ml_power["vig"]}
        if ml_power
        else None
    )

    pm_fusion = fuse_prediction_markets(markets.get("polymarket"), markets.get("kalshi"))
    p_pm_fair = pm_fusion["p_pm_fair"]

    model_win_pair = None
    if model_probs and model_probs.get("p_model_away_win") is not None and model_probs.get("p_model_home_win") is not None:
        model_win_pair = {
            "away": float(model_probs["p_model_away_win"]),
            "home": float(model_probs["p_model_home_win"]),
        }

    ev_vs_pm = _compute_ml_ev_block(p_pm_fair, lines["away_ml"], lines["home_ml"])
    ev_vs_model = _compute_ml_ev_block(model_win_pair, lines["away_ml"], lines["home_ml"])

    # Reference probabilities for candidate list (model spread + PM/Model ML)
    p_win_away = (model_win_pair or {}).get("away") or (p_pm_fair or {}).get("away")
    p_win_home = (model_win_pair or {}).get("home") or (p_pm_fair or {}).get("home")
    p_spread_away = (model_probs or {}).get("p_model_away_spread")
    p_spread_home = (model_probs or {}).get("p_model_home_spread")

    # Divergence between zero-vig prediction market and de-vigged traditional bookmaker
    divergence = None
    divergence_flag = "NO_BENCHMARK"
    if p_pm_fair and p_book_fair:
        diff_away = round(p_pm_fair["away"] - p_book_fair["away"], 6)
        diff_home = round(p_pm_fair["home"] - p_book_fair["home"], 6)
        divergence = {"away": diff_away, "home": diff_home}
        if pm_fusion["low_liquidity"]:
            divergence_flag = "LOW_LIQUIDITY"
        elif diff_away >= divergence_threshold:
            divergence_flag = "PM_STEAM_AWAY"
        elif diff_home >= divergence_threshold:
            divergence_flag = "PM_STEAM_HOME"
        else:
            divergence_flag = "ALIGNED"
    elif pm_fusion["low_liquidity"] and p_pm_fair:
        divergence_flag = "LOW_LIQUIDITY"

    candidates: list[dict[str, Any]] = []
    bet_specs = [
        ("ML_AWAY", lines["away_ml"], p_win_away),
        ("ML_HOME", lines["home_ml"], p_win_home),
        ("SPREAD_AWAY", lines["away_spread_odds"], p_spread_away),
        ("SPREAD_HOME", lines["home_spread_odds"], p_spread_home),
    ]

    total_devig = devig_multiplicative(lines["over_odds"], lines["under_odds"])
    if total_devig:
        bet_specs.append(("TOTAL_OVER", lines["over_odds"], total_devig["p_a"]))
        bet_specs.append(("TOTAL_UNDER", lines["under_odds"], total_devig["p_b"]))

    for market_type, am_odds, p_ref in bet_specs:
        dec = american_to_decimal(am_odds)
        ev = compute_expected_value(p_ref, dec)
        kelly = compute_kelly_fraction(p_ref, dec)
        if ev is not None:
            candidates.append(
                {
                    "market": market_type,
                    "american_odds": am_odds,
                    "decimal_odds": dec,
                    "p_ref": round(float(p_ref), 6),
                    "ev": ev,
                    "kelly_quarter": kelly,
                }
            )

    best_pick = max(candidates, key=lambda c: c["ev"]) if candidates else None
    primary_ev = ev_vs_pm["best"] if ev_vs_pm["best"] is not None else (best_pick["ev"] if best_pick else None)
    primary_market = ev_vs_pm["best_market"] if ev_vs_pm["best_market"] is not None else (best_pick["market"] if best_pick else None)
    primary_kelly = ev_vs_pm["kelly_quarter"] if ev_vs_pm["best"] is not None else (best_pick["kelly_quarter"] if best_pick else 0.0)

    return {
        "provider": lines["provider"],
        "away_ml": lines["away_ml"],
        "home_ml": lines["home_ml"],
        "p_book_fair": p_book_fair,
        "p_book_fair_multiplicative": (
            {"away": ml_mult["p_a"], "home": ml_mult["p_b"]} if ml_mult else None
        ),
        "p_pm_fair": p_pm_fair,
        "pm_total_volume": pm_fusion["total_volume"],
        "pm_low_liquidity": pm_fusion["low_liquidity"],
        "pm_venues": pm_fusion["venues"],
        "market_divergence": divergence,
        "divergence_flag": divergence_flag,
        "ev_vs_pm": ev_vs_pm,
        "ev_vs_model": ev_vs_model,
        "ev_candidates": candidates,
        "best_market": primary_market,
        "best_ev": primary_ev,
        "kelly_quarter": primary_kelly,
    }
