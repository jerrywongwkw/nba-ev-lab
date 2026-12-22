"""Unit tests for weekly Monday 06:00 HKT settlement and history deduplication."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from engine.weekly_history import HKT, build_weekly_history, get_week_bucket


def test_week_bucket_monday_0600_hkt_boundary() -> None:
    # 2026-12-21 is Monday; 05:59 HKT belongs to prior week 12/14 - 12/21
    dt_before = datetime(2026, 12, 21, 5, 59, 0, tzinfo=HKT).astimezone(timezone.utc)
    b_before = get_week_bucket(dt_before)
    assert b_before["week_id"] == "2026-12-14_to_2026-12-20"
    assert b_before["label"] == "12/14 – 12/21"

    # 2026-12-21 06:00 HKT belongs to new week 12/21 - 12/28
    dt_at = datetime(2026, 12, 21, 6, 0, 0, tzinfo=HKT).astimezone(timezone.utc)
    b_at = get_week_bucket(dt_at)
    assert b_at["week_id"] == "2026-12-21_to_2026-12-27"
    assert b_at["label"] == "12/21 – 12/28"


def _make_snapshot_game(
    gkey: str,
    eid: str,
    et_date: str,
    start_utc: str,
    *,
    home_spread: float = -3.5,
    over_under: float = 220.5,
    status: str = "STATUS_SCHEDULED",
    away_score: str = "0",
    home_score: str = "0",
) -> dict:
    return {
        "game_key": gkey,
        "espn_event_id": eid,
        "et_date": et_date,
        "start_time_utc": start_utc,
        "status": status,
        "away": {"abbr": "AAA", "score": away_score},
        "home": {"abbr": "BBB", "score": home_score},
        "markets": {
            "espn_books": [
                {
                    "spread": home_spread,
                    "away_spread_odds": -110,
                    "home_spread_odds": -110,
                    "over_under": over_under,
                    "over_odds": -110,
                    "under_odds": -110,
                    "away_ml": 130,
                    "home_ml": -150,
                }
            ]
        },
        "analytics": {
            "away_ml": 130,
            "home_ml": -150,
            "p_model_win": {"away": 0.40, "home": 0.60},
            "p_pm_fair": {"away": 0.42, "home": 0.58},
            "ev_vs_model": {"best": 0.02, "best_side": "home"},
            "spread_analytics": {
                "home_spread": home_spread,
                "away_spread_odds": -110,
                "home_spread_odds": -110,
                "model_probs": {"away_win": 0.45, "home_win": 0.55, "push": 0.0},
                "ev_spread_vs_model": {"best": 0.05, "best_side": "SPREAD_HOME"},
                "ev_spread_vs_pm": {"best": 0.03, "best_side": "SPREAD_HOME"},
            },
            "total_analytics": {
                "over_under": over_under,
                "over_odds": -110,
                "under_odds": -110,
                "model_probs": {"over_win": 0.54, "under_win": 0.46, "push": 0.0},
                "ev_total_vs_model": {"best": 0.03, "best_side": "TOTAL_OVER"},
            },
        },
    }


def test_sunday_late_game_pending_then_finalized_no_duplicate(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()

    # Starts Mon 05:30 HKT (2026-12-20T21:30:00Z) -> belongs to 12/14 - 12/21
    g_late = _make_snapshot_game("2026-12-20_AAA_BBB", "9001", "2026-12-20", "2026-12-20T21:30:00Z")
    snap = {"generated_at_utc": "2026-12-20T18:00:00Z", "slate_date_et": "20261220", "games": [g_late]}
    (snap_dir / "20261220_1800.json").write_text(json.dumps(snap), encoding="utf-8")

    # Settled at Mon 06:10 HKT (next week) before final score arrives
    now_mon = datetime(2026, 12, 21, 6, 10, 0, tzinfo=HKT).astimezone(timezone.utc)
    res1 = build_weekly_history(snap_dir, now_utc=now_mon, final_scores={})
    w_prev1 = next(w for w in res1["weeks"] if w["week_id"] == "2026-12-14_to_2026-12-20")
    assert w_prev1["state"] == "SETTLING_PENDING"
    assert w_prev1["pending_count"] == 1
    assert all(r["result"] == "PENDING" for r in w_prev1["records"])
    rec_count_1 = len(w_prev1["records"])

    # Later final score arrives (home wins 115-105 -> covers -3.5 & hits Over 220.5? 220 -> Under; use 118-105=223 Over!)
    res2 = build_weekly_history(
        snap_dir,
        now_utc=now_mon + timedelta(hours=2),
        final_scores={"9001": {"away_score": 105.0, "home_score": 118.0}},
    )
    w_prev2 = next(w for w in res2["weeks"] if w["week_id"] == "2026-12-14_to_2026-12-20")
    assert w_prev2["state"] == "FINALIZED"
    assert w_prev2["pending_count"] == 0
    assert len(w_prev2["records"]) == rec_count_1  # No duplicate records
    assert all(r["result"] == "WIN" for r in w_prev2["records"])
    assert w_prev2["summary"]["spread"]["ev_vs_model"]["wins"] == 1


def test_pre_calibration_2026_12_17_excluded_from_kpi(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()

    # Both in week 12/14 - 12/21, one pre-calibration (12/17) and one post-calibration (12/19)
    g_old = _make_snapshot_game("2026-12-17_AAA_BBB", "8001", "2026-12-17", "2026-12-18T00:00:00Z")
    g_new = _make_snapshot_game("2026-12-19_AAA_BBB", "8002", "2026-12-19", "2026-12-20T00:00:00Z")
    (snap_dir / "s1.json").write_text(
        json.dumps({"generated_at_utc": "2026-12-17T14:00:00Z", "slate_date_et": "20261217", "games": [g_old]}),
        encoding="utf-8",
    )
    (snap_dir / "s2.json").write_text(
        json.dumps({"generated_at_utc": "2026-12-19T14:00:00Z", "slate_date_et": "20261219", "games": [g_new]}),
        encoding="utf-8",
    )

    scores = {
        "8001": {"away_score": 120.0, "home_score": 100.0},  # Pre-cal LOSS
        "8002": {"away_score": 100.0, "home_score": 115.0},  # Post-cal WIN
    }
    now_mon = datetime(2026, 12, 21, 10, 0, 0, tzinfo=HKT).astimezone(timezone.utc)
    res = build_weekly_history(snap_dir, now_utc=now_mon, final_scores=scores)
    wk = next(w for w in res["weeks"] if w["week_id"] == "2026-12-14_to_2026-12-20")
    assert wk["pre_calibration_count"] == 1
    # Only post-calibration 12/19 counts toward main KPI summary
    assert wk["summary"]["spread"]["settled"] == 1
    assert wk["summary"]["spread"]["ev_vs_model"]["wins"] == 1
    assert wk["summary"]["spread"]["ev_vs_model"]["losses"] == 0
    old_recs = [r for r in wk["records"] if r["game_key"] == "2026-12-17_AAA_BBB"]
    assert old_recs and all(r["pre_calibration"] is True for r in old_recs)


def test_weekly_history_hash_skips_redundant_write(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()
    out_file = tmp_path / "weekly_history.json"

    g1 = _make_snapshot_game("2026-12-19_AAA_BBB", "8002", "2026-12-19", "2026-12-20T00:00:00Z")
    (snap_dir / "s1.json").write_text(
        json.dumps({"generated_at_utc": "2026-12-19T14:00:00Z", "slate_date_et": "20261219", "games": [g1]}),
        encoding="utf-8",
    )
    scores = {"8002": {"away_score": 100.0, "home_score": 115.0}}

    t1 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=HKT).astimezone(timezone.utc)
    t2 = datetime(2026, 12, 22, 15, 0, 0, tzinfo=HKT).astimezone(timezone.utc)

    r1 = build_weekly_history(snap_dir, out_file, final_scores=scores, now_utc=t1)
    assert r1["_changed"] is True
    raw1 = out_file.read_text(encoding="utf-8")

    r2 = build_weekly_history(snap_dir, out_file, final_scores=scores, now_utc=t2)
    assert r2["_changed"] is False
    assert r2["_sha256"] == r1["_sha256"]
    assert out_file.read_text(encoding="utf-8") == raw1


def test_weekly_history_caps_at_12_weeks_from_14_weeks(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()

    # Create 14 distinct weekly games spaced 7 days apart (newest is 2027-03-22 week)
    base_mon = datetime(2026, 12, 21, 10, 0, 0, tzinfo=HKT)
    scores: dict[str, dict[str, float]] = {}
    expected_week_ids: list[str] = []

    for i in range(14):
        dt_hkt = base_mon + timedelta(days=7 * i)
        dt_utc = dt_hkt.astimezone(timezone.utc)
        et_date = dt_hkt.date().isoformat()
        eid = f"70{i:02d}"
        gkey = f"{et_date}_AAA_BBB"
        game = _make_snapshot_game(gkey, eid, et_date, dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))
        snap = {
            "generated_at_utc": (dt_utc - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "slate_date_et": et_date.replace("-", ""),
            "games": [game],
        }
        (snap_dir / f"w_{i:02d}.json").write_text(json.dumps(snap), encoding="utf-8")
        scores[eid] = {"away_score": 100.0, "home_score": 112.0}
        expected_week_ids.append(get_week_bucket(dt_utc)["week_id"])

    now_latest = (base_mon + timedelta(days=7 * 13 + 1)).astimezone(timezone.utc)
    res = build_weekly_history(snap_dir, final_scores=scores, now_utc=now_latest)

    assert res["meta"]["window_weeks"] == 12
    assert res["meta"]["total_available_weeks"] == 14
    assert len(res["weeks"]) == 12

    returned_ids = [w["week_id"] for w in res["weeks"]]
    # Must retain the newest 12 weeks (reverse chronological) and drop oldest 2 weeks
    assert returned_ids == list(reversed(expected_week_ids[2:]))
    assert expected_week_ids[0] not in returned_ids
    assert expected_week_ids[1] not in returned_ids
