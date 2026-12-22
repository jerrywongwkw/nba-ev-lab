"""Unit and boundary tests for de-vigging, PM fusion, EV, Kelly, and anti-leakage."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from build_snapshot import (
    _build_line_movement,
    build_recommended_combos,
    compute_substantive_hash,
    write_snapshot_if_changed,
)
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

    def _make_snap(ts: str, vol: float, liq: float, oi: float, spread: float, prob_tiny: float) -> dict:
        return {
            "generated_at_utc": ts,
            "slate_date_et": "20261221",
            "games": [
                {
                    "game_key": "2026-12-21_NYK_CLE",
                    "status": "STATUS_SCHEDULED",
                    "away": {"score": "0"},
                    "home": {"score": "0"},
                    "markets": {
                        "espn_books": [{"provider": "Draft Kings", "spread": spread, "away_ml": 105, "home_ml": -125}],
                        "polymarket": {"away_prob": prob_tiny, "home_prob": 1.0 - prob_tiny, "best_bid": 0.48, "best_ask": 0.49, "volume": vol, "liquidity": liq},
                        "kalshi": {"away": {"yes_bid": 0.47, "yes_ask": 0.49, "mid_price": 0.48, "volume": vol, "open_interest": oi}},
                    },
                    "analytics": {"home_spread": spread, "p_pm_fair": {"away": prob_tiny, "home": 1.0 - prob_tiny}},
                    "injuries": {"away": [], "home": []},
                }
            ],
        }

    snap1 = _make_snap("2026-12-21T14:00:00Z", 50000.12, 120000.55, 8000.1, -2.5, 0.4801)
    # Only timestamp, volume, liquidity, open_interest, and 4th-decimal jitter changed -> same hash
    snap2 = _make_snap("2026-12-21T15:00:00Z", 65432.89, 145000.99, 9999.9, -2.5, 0.4804)
    # Substantive spread change -> different hash
    snap3 = _make_snap("2026-12-21T15:05:00Z", 65432.89, 145000.99, 9999.9, -3.5, 0.4804)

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
    # Single snapshot with ESPN open fallback: -1.5 spread and +2.0 total must stay STEADY under tightened thresholds
    cur = {"ts": "2026-12-17T14:00:00Z", "provider": "Draft Kings", "book_away": 0.40, "pm_away": 0.42, "home_spread": -5.5, "over_under": 226.5}
    mv_steady, hist_open = _build_line_movement(
        [],
        cur,
        [{"provider": "Draft Kings", "open_spread": -4.0, "open_over_under": 224.5, "open_away_ml": 150, "open_home_ml": -175}],
    )
    assert mv_steady["open"]["source"] == "espn_open"
    assert mv_steady["delta"]["home_spread"] == -1.5
    assert mv_steady["delta"]["over_under"] == 2.0
    assert mv_steady["steam_flag"] == "STEADY"
    assert len(hist_open) == 1

    # -2.0 spread triggers SPREAD_STEAM; +2.5 total triggers TOTAL_STEAM
    mv_sp_steam, _ = _build_line_movement(
        [],
        cur,
        [{"provider": "Draft Kings", "open_spread": -3.5, "open_over_under": 224.5}],
    )
    assert mv_sp_steam["steam_flag"] == "SPREAD_STEAM"
    mv_tot_steam, _ = _build_line_movement(
        [],
        cur,
        [{"provider": "Draft Kings", "open_spread": -4.5, "open_over_under": 224.0}],
    )
    assert mv_tot_steam["steam_flag"] == "TOTAL_STEAM"

    # Cross-provider history point must be ignored
    mv_xprov, _ = _build_line_movement(
        [{"ts": "2026-12-17T12:00:00Z", "provider": "OtherBook", "book_away": 0.45, "pm_away": 0.42, "home_spread": -1.5, "over_under": 220.0}],
        cur,
        [{"provider": "Draft Kings", "open_spread": -5.5, "open_over_under": 226.5}],
    )
    assert mv_xprov["delta"]["home_spread"] == 0.0
    assert mv_xprov["steam_flag"] == "STEADY"

    # >10 points must downsample cleanly to 10 points keeping first & last
    many = [
        {"ts": f"2026-12-17T{10+i:02d}:00:00Z", "provider": "Draft Kings", "book_away": 0.40 + i * 0.005, "pm_away": 0.41, "home_spread": -4.5, "over_under": 225.0}
        for i in range(12)
    ]
    mv_many, hist_many = _build_line_movement(many, cur, [])
    assert len(hist_many) == 10
    assert hist_many[0]["ts"] == many[0]["ts"]
    assert hist_many[-1]["ts"] == cur["ts"]
    assert mv_many["open"]["source"] == "snapshot"


def test_multiday_backfill_single_snapshot_clv_and_push_settlement(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()

    # Pre-calibration game (2026-12-17) with 2 pregame snapshots
    s1 = {
        "generated_at_utc": "2026-12-17T14:00:00Z",
        "slate_date_et": "20261217",
        "games": [
            {
                "game_key": "2026-12-17_AAA_BBB",
                "espn_event_id": "1001",
                "et_date": "2026-12-17",
                "start_time_utc": "2026-12-18T00:00:00Z",
                "status": "STATUS_SCHEDULED",
                "away": {"abbr": "AAA", "score": "0"},
                "home": {"abbr": "BBB", "score": "0"},
                "markets": {"espn_books": [{"away_ml": 100, "home_ml": -120, "spread": -5.0, "over_under": 220.0}]},
                "analytics": {
                    "away_ml": 100,
                    "home_ml": -120,
                    "p_model_win": {"away": 0.50, "home": 0.50},
                    "p_pm_fair": {"away": 0.45, "home": 0.55},
                    "p_book_fair": {"away": 0.46, "home": 0.54},
                    "ev_vs_model": {"best": 0.05, "best_side": "home"},
                },
            }
        ],
    }
    s2 = {
        "generated_at_utc": "2026-12-17T23:00:00Z",
        "slate_date_et": "20261217",
        "games": [
            {
                **s1["games"][0],
                "analytics": {
                    **s1["games"][0]["analytics"],
                    "p_pm_fair": {"away": 0.40, "home": 0.60},
                },
            }
        ],
    }
    # Post-calibration (2026-12-18): 1 single-snapshot game with exact integer spread & total PUSH!
    s3 = {
        "generated_at_utc": "2026-12-18T14:00:00Z",
        "slate_date_et": "20261218",
        "games": [
            {
                "game_key": "2026-12-18_CCC_DDD",
                "espn_event_id": "1002",
                "et_date": "2026-12-18",
                "start_time_utc": "2026-12-19T00:00:00Z",
                "status": "STATUS_SCHEDULED",
                "away": {"abbr": "CCC", "score": "0"},
                "home": {"abbr": "DDD", "score": "0"},
                "markets": {"espn_books": [{"away_ml": 100, "home_ml": -120, "spread": -5.0, "away_spread_odds": -110, "home_spread_odds": -110, "over_under": 220.0, "over_odds": -110, "under_odds": -110}]},
                "analytics": {
                    "away_ml": 100,
                    "home_ml": -120,
                    "p_model_win": {"away": 0.40, "home": 0.60},
                    "p_pm_fair": {"away": 0.40, "home": 0.60},
                    "p_book_fair": {"away": 0.45, "home": 0.55},
                    "ev_vs_pm": {"best": 0.05, "best_side": "home"},
                    "spread_analytics": {
                        "home_spread": -5.0,
                        "away_spread_odds": -110,
                        "home_spread_odds": -110,
                        "model_probs": {"away_win": 0.45, "home_win": 0.53, "push": 0.02},
                        "ev_spread_vs_model": {"best": 0.03, "best_side": "SPREAD_HOME"},
                    },
                    "total_analytics": {
                        "over_under": 220.0,
                        "over_odds": -110,
                        "under_odds": -110,
                        "model_probs": {"over_win": 0.53, "under_win": 0.45, "push": 0.02},
                        "ev_total_vs_model": {"best": 0.03, "best_side": "TOTAL_OVER"},
                    },
                },
            }
        ],
    }

    (snap_dir / "s1.json").write_text(json.dumps(s1), encoding="utf-8")
    (snap_dir / "s2.json").write_text(json.dumps(s2), encoding="utf-8")
    (snap_dir / "s3.json").write_text(json.dumps(s3), encoding="utf-8")

    # Backfilled scores: 1001 home wins 110-100; 1002 home wins 112.5? No: 112.5+107.5=220, diff=5 (exact PUSH on -5.0 & 220.0 -> 112.5 impossible, use 112-108? Wait: 112.5 -> use home_spread=-4.0, or 112-108 diff=4, total=220 push)
    final_scores = {
        "1001": {"away_score": 100.0, "home_score": 110.0},
        "1002": {"away_score": 107.5, "home_score": 112.5},  # exact -5.0 spread push AND 220.0 total push
    }
    stats = settle_snapshots(snap_dir, final_scores=final_scores)
    assert stats["all_time"]["sample_size"] == 2
    assert stats["post_calibration"]["sample_size"] == 1
    # Single-snapshot game 1002 must be excluded from CLV average
    assert stats["all_time"]["clv_sample_size"] == 1
    assert stats["all_time"]["ml"]["avg_clv_model"] == 0.10  # 0.60 - 0.50 from game 1001 only
    assert stats["post_calibration"]["clv_sample_size"] == 0
    assert stats["post_calibration"]["ml"]["avg_clv_model"] is None
    # Push settlement: stake refunded (0.0 ROI) and excluded from Brier sample
    assert stats["post_calibration"]["spread"]["push_count"] == 1
    assert stats["post_calibration"]["spread"]["sample_size"] == 0
    assert stats["post_calibration"]["spread"]["ev_vs_model"]["roi"] == 0.0
    assert stats["post_calibration"]["total"]["push_count"] == 1
    assert stats["post_calibration"]["total"]["sample_size"] == 0
    assert stats["post_calibration"]["total"]["ev_vs_model"]["roi"] == 0.0


def test_recommended_combos_no_same_game_parlay_and_push_ev() -> None:
    def _mock_game(
        gkey: str,
        away: str,
        home: str,
        spread: float,
        sp_pw: float,
        sp_pp: float,
        sp_ev_mod: float,
        sp_ev_pm: float | None,
        tot_line: float,
        tot_pw: float,
        tot_ev_mod: float,
        *,
        status: str = "STATUS_SCHEDULED",
        low_liq: bool = False,
    ) -> dict:
        return {
            "game_key": gkey,
            "status": status,
            "away": {"abbr": away},
            "home": {"abbr": home},
            "analytics": {
                "pm_low_liquidity": low_liq,
                "movement": {"open": {"home_spread": spread, "over_under": tot_line}, "steam_flag": "STEADY"},
                "spread_analytics": {
                    "home_spread": spread,
                    "away_spread_odds": -110,
                    "home_spread_odds": -110,
                    "model_probs": {"away_win": round(1.0 - sp_pw - sp_pp, 6), "home_win": sp_pw, "push": sp_pp},
                    "pm_probs": {"away_win": round(1.0 - sp_pw - sp_pp, 6), "home_win": sp_pw, "push": sp_pp} if sp_ev_pm is not None else None,
                    "ev_spread_vs_model": {"SPREAD_AWAY": -0.05, "SPREAD_HOME": sp_ev_mod},
                    "ev_spread_vs_pm": {"SPREAD_AWAY": -0.05, "SPREAD_HOME": sp_ev_pm} if sp_ev_pm is not None else {},
                },
                "total_analytics": {
                    "over_under": tot_line,
                    "over_odds": -110,
                    "under_odds": -110,
                    "model_probs": {"over_win": tot_pw, "under_win": round(1.0 - tot_pw, 6), "push": 0.0},
                    "ev_total_vs_model": {"TOTAL_OVER": tot_ev_mod, "TOTAL_UNDER": -0.05},
                },
            },
        }

    # Game 1: BOTH spread (+0.05 dual-track) and total (+0.04) are +EV (half-point lines)
    g1 = _mock_game("2026-12-22_AAA_BBB", "AAA", "BBB", -3.5, 0.55, 0.0, 0.05, 0.06, 224.5, 0.545, 0.04)
    # Game 2: Integer spread -5.0 with push=0.04 and +EV; total negative
    g2 = _mock_game("2026-12-22_CCC_DDD", "CCC", "DDD", -5.0, 0.53, 0.04, 0.051818, 0.051818, 220.5, 0.48, -0.08)
    # Game 3: Half-point total +EV; spread negative
    g3 = _mock_game("2026-12-22_EEE_FFF", "EEE", "FFF", -2.5, 0.48, 0.0, -0.08, -0.07, 230.5, 0.54, 0.030909)
    # Game 4 & 5: Low liquidity and STATUS_FINAL must be ignored
    g4 = _mock_game("2026-12-22_GGG_HHH", "GGG", "HHH", -1.5, 0.60, 0.0, 0.14, 0.14, 215.5, 0.60, 0.14, low_liq=True)
    g5 = _mock_game("2026-12-22_III_JJJ", "III", "JJJ", -1.5, 0.60, 0.0, 0.14, 0.14, 215.5, 0.60, 0.14, status="STATUS_FINAL")

    res = build_recommended_combos([g1, g2, g3, g4, g5], post_calibration_sample_size=36)
    assert res["meta"]["policy"] == "independent_cross_game_only"
    assert res["meta"]["post_calibration_sample_size"] == 36
    assert res["watchlist"] == []
    assert len(res["singles_spread"]) == 2
    assert len(res["singles_total"]) == 2
    assert len(res["parlays_2"]) == 2
    assert len(res["parlays_3"]) == 1

    # No parlay may ever mix legs from the same game_key or include excluded games
    for combo in res["parlays_2"] + res["parlays_3"]:
        gkeys = [leg["game_key"] for leg in combo["legs"]]
        assert len(gkeys) == len(set(gkeys))
        assert "2026-12-22_GGG_HHH" not in gkeys
        assert "2026-12-22_III_JJJ" not in gkeys

    # Verify push-aware parlay EV formula on the 3-leg parlay (includes integer -5.0 from g2)
    p3 = res["parlays_3"][0]
    assert p3["has_integer_line"] is True
    expected_ev3 = math.prod(leg["p_win"] * leg["decimal_odds"] + leg["p_push"] for leg in p3["legs"]) - 1.0
    assert math.isclose(p3["ev_combo"], expected_ev3, abs_tol=1e-5)
    assert 0.0 < p3["kelly_stake"] <= 0.0075

    # Best 2-leg parlay must prioritize half-point (.5) games (g1 + g3) over integer line (g2)
    assert res["parlays_2"][0]["has_integer_line"] is False
    assert 0.0 < res["parlays_2"][0]["kelly_stake"] <= 0.01


def test_recommended_combos_watchlist_when_no_positive_ev() -> None:
    g1 = {
        "game_key": "2026-12-22_AAA_BBB",
        "status": "STATUS_SCHEDULED",
        "away": {"abbr": "AAA"},
        "home": {"abbr": "BBB"},
        "analytics": {
            "pm_low_liquidity": False,
            "movement": {"open": {"home_spread": -2.5, "over_under": 225.5}, "steam_flag": "STEADY"},
            "spread_analytics": {
                "home_spread": -2.5,
                "away_spread_odds": -110,
                "home_spread_odds": -110,
                "model_probs": {"away_win": 0.51, "home_win": 0.49, "push": 0.0},
                "ev_spread_vs_model": {"SPREAD_AWAY": -0.026364, "SPREAD_HOME": -0.064545},
            },
            "total_analytics": {
                "over_under": 225.5,
                "over_odds": -110,
                "under_odds": -110,
                "model_probs": {"over_win": 0.52, "under_win": 0.48, "push": 0.0},
                "ev_total_vs_model": {"TOTAL_OVER": -0.007273, "TOTAL_UNDER": -0.083636},
            },
        },
    }
    res = build_recommended_combos([g1], post_calibration_sample_size=36)
    assert res["singles_spread"] == []
    assert res["singles_total"] == []
    assert res["parlays_2"] == []
    assert res["parlays_3"] == []
    assert len(res["watchlist"]) == 2
    assert all(item["ev_qualified"] is False and item["kelly_stake"] == 0.0 for item in res["watchlist"])
    assert res["watchlist"][0]["ev_combo"] >= res["watchlist"][1]["ev_combo"]
