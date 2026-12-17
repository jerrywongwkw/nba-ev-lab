"""Unit and boundary tests for de-vigging, PM fusion, EV, Kelly, and anti-leakage."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from build_snapshot import _build_line_movement, compute_substantive_hash, write_snapshot_if_changed
from engine.backtest import compute_lagged_rolling_margins, settle_snapshots
from engine.devig import (
    american_to_decimal,
    compute_ev_with_push,
    compute_expected_value,
    compute_kelly_fraction,
    compute_kelly_with_push,
    decimal_to_american,
    devig_multiplicative,
    devig_power,
    evaluate_markets,
    fuse_prediction_markets,
    pm_fair_spread_from_prob,
    spread_probs_with_push,
    total_probs_with_push,
)
from engine.model import compute_pregame_team_features, predict_game, score_injury_impact


def test_odds_conversion_valid_and_roundtrip() -> None:
    assert american_to_decimal(100) == 2.0
    assert american_to_decimal(-100) == 2.0
    assert american_to_decimal(150) == 2.5
    assert american_to_decimal(-200) == 1.5
    assert math.isclose(american_to_decimal(-110), 1.909091, rel_tol=1e-5)

    assert decimal_to_american(2.5) == 150.0
    assert decimal_to_american(1.5) == -200.0
    assert decimal_to_american(2.0) == 100.0


@pytest.mark.parametrize("bad_american", [None, 0, 50, -50, -99.9, True, float("nan"), float("inf")])
def test_invalid_american_odds_safe_and_strict(bad_american) -> None:
    assert american_to_decimal(bad_american) is None
    with pytest.raises(ValueError):
        american_to_decimal(bad_american, strict=True)


@pytest.mark.parametrize("bad_decimal", [None, 1.0, 0.9, -2.0, False, float("nan"), float("inf")])
def test_invalid_decimal_odds_safe_and_strict(bad_decimal) -> None:
    assert decimal_to_american(bad_decimal) is None
    with pytest.raises(ValueError):
        decimal_to_american(bad_decimal, strict=True)


def test_devig_probabilities_sum_to_one() -> None:
    m_even = devig_multiplicative(-110, -110)
    assert m_even is not None
    assert math.isclose(m_even["p_a"] + m_even["p_b"], 1.0, abs_tol=1e-6)
    assert math.isclose(m_even["p_a"], 0.5, abs_tol=1e-6)
    assert m_even["vig"] > 0.0

    p_asym = devig_power(-250, 210)
    m_asym = devig_multiplicative(-250, 210)
    assert p_asym is not None and m_asym is not None
    assert math.isclose(p_asym["p_a"] + p_asym["p_b"], 1.0, abs_tol=1e-6)
    assert math.isclose(m_asym["p_a"] + m_asym["p_b"], 1.0, abs_tol=1e-6)
    # Power method corrects favorite-longshot bias (higher prob for strong favorite)
    assert p_asym["p_a"] > m_asym["p_a"]

    assert devig_multiplicative(None, -110) is None
    assert devig_power(50, -110) is None


def test_ev_and_kelly_boundaries() -> None:
    # Positive EV: p=0.55 at 2.00 decimal -> EV=+0.10, full Kelly=0.10, quarter Kelly=0.025
    ev_pos = compute_expected_value(0.55, 2.0)
    assert ev_pos == 0.10
    assert compute_kelly_fraction(0.55, 2.0) == 0.025

    # Zero EV and Negative EV must yield 0.0 Kelly
    assert compute_expected_value(0.50, 2.0) == 0.0
    assert compute_kelly_fraction(0.50, 2.0) == 0.0
    assert compute_expected_value(0.45, 2.0) == -0.10
    assert compute_kelly_fraction(0.45, 2.0) == 0.0

    # Cap at max_fraction
    assert compute_kelly_fraction(0.95, 5.0, multiplier=0.25, max_fraction=0.10) == 0.10

    # Invalid boundaries
    assert compute_expected_value(0.0, 2.0) is None
    assert compute_expected_value(1.0, 2.0) is None
    assert compute_expected_value(0.55, 1.0) is None
    assert compute_kelly_fraction(None, 2.0) == 0.0


def test_prediction_market_fusion_and_liquidity_filter() -> None:
    fused = fuse_prediction_markets(
        {"away_prob": 0.60, "home_prob": 0.40, "best_bid": 0.59, "best_ask": 0.61, "volume": 50000},
        {"away": {"mid_price": 0.40, "volume": 200}, "home": {"mid_price": 0.60, "volume": 200}},
    )
    assert fused["p_pm_fair"] is not None
    assert fused["low_liquidity"] is False
    # Liquid Polymarket ($50k) must dominate illiquid Kalshi ($400 * 0.15 weight)
    assert fused["p_pm_fair"]["away"] > 0.59

    low_liq = fuse_prediction_markets(
        {"away_prob": 0.55, "home_prob": 0.45, "best_bid": 0.45, "best_ask": 0.65, "volume": 300},
        None,
    )
    assert low_liq["low_liquidity"] is True

    empty = fuse_prediction_markets(None, None)
    assert empty["p_pm_fair"] is None
    assert empty["low_liquidity"] is True


def test_evaluate_markets_divergence_signal() -> None:
    markets = {
        "espn_books": [{"provider": "Draft Kings", "away_ml": 100, "home_ml": -120}],
        "polymarket": {"away_prob": 0.55, "home_prob": 0.45, "best_bid": 0.54, "best_ask": 0.56, "volume": 60000},
        "kalshi": None,
    }
    res = evaluate_markets(markets, model_probs={"p_model_away_win": 0.56, "p_model_home_win": 0.44})
    assert res["divergence_flag"] == "PM_STEAM_AWAY"
    assert res["ev_vs_pm"]["best_market"] == "ML_AWAY"
    assert res["ev_vs_pm"]["best"] is not None and res["ev_vs_pm"]["best"] > 0.0
    assert res["ev_vs_model"]["best_market"] == "ML_AWAY"
    assert res["ev_vs_model"]["best"] > res["ev_vs_pm"]["best"]
    assert res["best_market"] == "ML_AWAY"
    assert res["best_ev"] == res["ev_vs_pm"]["best"]
    assert res["kelly_quarter"] > 0.0


def test_model_injury_cap_and_market_calibration() -> None:
    inj = score_injury_impact(
        [
            {"status": "Out"},
            {"status": "Out"},
            {"status": "Out"},
            {"status": "Out"},
            {"status": "Questionable"},
            {"status": "Day-To-Day"},
        ]
    )
    assert inj["penalty_pts"] == 2.5  # Capped at 2.5 pts
    assert inj["high_risk"] is True

    game = {
        "et_date": "2026-12-17",
        "away": {"espn_id": "6", "record": "15-10"},
        "home": {"espn_id": "20", "record": "18-9"},
        "markets": {"espn_books": [{"spread": -7.5}]},
        "injuries": {"away": [], "home": []},
    }
    cache = {
        "6": [{"et_date": "2026-12-15", "margin": 5.0}],
        "20": [{"et_date": "2026-12-15", "margin": -10.0}],
    }
    cal = predict_game(
        game,
        schedule_cache=cache,
        market_prior={"away": 0.27, "home": 0.73},
        model_weight=0.30,
    )
    assert cal["calibrated_with_market"] is True
    assert math.isclose(cal["p_model_win"]["away"] + cal["p_model_win"]["home"], 1.0, abs_tol=1e-6)
    # Calibrated probability must sit between raw model and 0.27 market prior
    assert min(cal["p_raw_win"]["away"], 0.27) <= cal["p_model_win"]["away"] <= max(cal["p_raw_win"]["away"], 0.27)


def test_anti_leakage_strict_lagging_and_empty_snapshots(tmp_path: Path) -> None:
    # Future extreme outlier (+99 on 2026-12-17 and +99 on 2026-12-18) must NOT leak into 2026-12-17 pregame
    history = [
        {"et_date": "2026-12-14", "margin": 4.0},
        {"et_date": "2026-12-16", "margin": -2.0},
        {"et_date": "2026-12-17", "margin": 99.0},
        {"et_date": "2026-12-18", "margin": 99.0},
    ]
    feat = compute_pregame_team_features(history, "2026-12-17")
    assert feat["games_played"] == 2
    assert feat["season_margin"] == 1.0
    assert feat["is_b2b"] is True

    lagged = compute_lagged_rolling_margins(history, window=2)
    assert lagged[0] is None
    assert lagged[1] == 4.0
    assert lagged[2] == 1.0  # Only uses Dec 14 (+4) and Dec 16 (-2), NEVER Dec 17 (+99)

    empty_stats = settle_snapshots(tmp_path / "snapshots")
    assert empty_stats["sample_size"] == 0
    assert empty_stats["records"] == []


def test_snapshot_hash_skips_timestamp_only_diff(tmp_path: Path) -> None:
    out_file = tmp_path / "today.json"
    snap1 = {"generated_at_utc": "2026-12-17T14:00:00Z", "slate_date_et": "20261217", "games": [{"k": 1}]}
    snap2 = {"generated_at_utc": "2026-12-17T15:00:00Z", "slate_date_et": "20261217", "games": [{"k": 1}]}
    snap3 = {"generated_at_utc": "2026-12-17T15:05:00Z", "slate_date_et": "20261217", "games": [{"k": 2}]}

    changed1, h1 = write_snapshot_if_changed(snap1, out_file)
    assert changed1 is True
    assert h1 == compute_substantive_hash(snap2)

    changed2, h2 = write_snapshot_if_changed(snap2, out_file)
    assert changed2 is False
    assert h2 == h1
    assert "14:00:00Z" in out_file.read_text(encoding="utf-8")

    changed3, h3 = write_snapshot_if_changed(snap3, out_file)
    assert changed3 is True
    assert h3 != h1


def test_integer_spread_and_total_push_ev() -> None:
    # Integer spread -5.0 with projected home margin +5.0 must yield symmetric win/loss and >0 push
    sp_int = spread_probs_with_push(5.0, -5.0, sigma=13.0)
    assert sp_int["is_integer_line"] is True
    assert sp_int["push"] > 0.02
    assert math.isclose(sp_int["away_win"] + sp_int["home_win"] + sp_int["push"], 1.0, abs_tol=1e-6)
    assert math.isclose(sp_int["away_win"], sp_int["home_win"], abs_tol=1e-6)

    # Half-point spread -5.5 must have 0.0 push
    sp_half = spread_probs_with_push(5.0, -5.5, sigma=13.0)
    assert sp_half["is_integer_line"] is False
    assert sp_half["push"] == 0.0

    # Integer total 225.0 with proj_total 228.0
    tp_int = total_probs_with_push(228.0, 225.0, sigma=18.5)
    assert tp_int["is_integer_line"] is True
    assert tp_int["push"] > 0.01
    assert tp_int["over_win"] > tp_int["under_win"]
    assert math.isclose(tp_int["over_win"] + tp_int["under_win"] + tp_int["push"], 1.0, abs_tol=1e-6)

    # Push-aware EV: P_win=0.52, P_loss=0.44 (P_push=0.04) at dec=2.0 -> 0.52*1 - 0.44 = +0.08
    ev_push = compute_ev_with_push(0.52, 0.44, 2.0)
    assert ev_push == 0.08
    assert compute_kelly_with_push(0.52, 0.44, 2.0) == 0.02
    assert compute_kelly_with_push(0.45, 0.51, 2.0) == 0.0

    # Inverse normal PM fair spread
    assert pm_fair_spread_from_prob(0.5) == 0.0
    assert pm_fair_spread_from_prob(0.75) < 0.0


def test_line_movement_and_history_cap() -> None:
    # Single snapshot with ESPN open fallback
    cur = {"ts": "2026-12-17T14:00:00Z", "book_away": 0.40, "pm_away": 0.42, "home_spread": -5.5, "over_under": 226.5}
    mv_open, hist_open = _build_line_movement(
        [],
        cur,
        [{"open_spread": -4.0, "open_over_under": 224.5, "open_away_ml": 150, "open_home_ml": -175}],
    )
    assert mv_open["open"]["source"] == "espn_open"
    assert mv_open["delta"]["home_spread"] == -1.5
    assert mv_open["delta"]["over_under"] == 2.0
    assert mv_open["steam_flag"] == "SPREAD_STEAM"
    assert len(hist_open) == 1

    # >10 points must downsample cleanly to 10 points keeping first & last
    many = [
        {"ts": f"2026-12-17T{10+i:02d}:00:00Z", "book_away": 0.40 + i * 0.005, "pm_away": 0.41, "home_spread": -4.5, "over_under": 225.0}
        for i in range(12)
    ]
    mv_many, hist_many = _build_line_movement(many, cur, [])
    assert len(hist_many) == 10
    assert hist_many[0]["ts"] == many[0]["ts"]
    assert hist_many[-1]["ts"] == cur["ts"]
    assert mv_many["open"]["source"] == "snapshot"
