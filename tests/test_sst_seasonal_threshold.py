"""
Phase 1 Step 3b, task (3): SST single-point policy documentation + a
synthetic 15°C-boundary threshold test.

SST single-point policy (confirmed by reading the code, not assumed):
there are actually TWO different SST-sourcing behaviors live in this
codebase today, not one unified "policy" -- this test file (and the
module docstrings of start.py's _compute_score_field() and
jobs/compute_forecast.py) document the real split rather than claiming a
single policy that does not match the code:

  - get_forecast()'s own live-network path (start.py L~1355,
    get_sea_surface_temperature(lat, lon, ...)) and its enhanced-prefetch-
    bundle path (start.py's _load_enhanced_prefetch_bundle(),
    marine_forecast_request(lat, lon)) BOTH fetch SST at the REQUESTING
    SPOT's own lat/lon -- a real per-spot Marine API value.
  - start.py's _compute_score_field() (the 49-point island-distribution
    grid, L~5630-5632: "島中心1点で代表し全48格子点に共通適用する") and
    jobs/compute_forecast.py's batch job (334 spots, see that module's
    own docstring item 2) BOTH instead reuse ONE shared island-center
    Marine API snapshot (open_meteo_prefetch.ISLAND_CENTER_LAT/LON) for
    EVERY point, on the stated grounds that Rishiri's ~20km diameter
    means SST's spatial variation across the island is small relative to
    the score impact of crossing assess_sst_fog_risk()'s 15°C/10°C
    thresholds.

This is a genuine, confirmed input-equivalence gap between
jobs/compute_forecast.py (batch) and get_forecast() (live): the SAME
single island-center SST value is shared by all 334 spots in the batch
job, whereas the live path fetches a value specific to the requested
spot's own coordinates. Given Rishiri's small size this is expected to
rarely matter in practice, but it is NOT exercised or asserted away by
this file -- SST is deliberately left out of
tests/test_step3b_fixture_comparison.py's day-loop input (both code
paths there are fed the SAME synthetic sst_list explicitly, which is why
that comparison test passes regardless of this gap). What THIS file
checks instead is the threshold function itself: that assess_sst_fog_risk()
behaves correctly and identically (it is the one, single function both
code paths call -- see _apply_local_risk_adjustments()'s own docstring,
"/api/forecast と _compute_score_field の両方がここを呼ぶ") right at the
15°C boundary, using synthetic SST values (14.9°C / 15.1°C, as named in
the Step 3b task) rather than any live Marine API fetch.

Run from project root:
    python -m pytest tests/test_sst_seasonal_threshold.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import start  # noqa: E402


def test_sst_just_below_15c_is_high_fog_risk():
    assert start.assess_sst_fog_risk(14.9) == "high"


def test_sst_just_above_15c_is_low_fog_risk_without_warm_air():
    assert start.assess_sst_fog_risk(15.1) == "low"


def test_sst_just_below_10c_is_very_high_fog_risk():
    assert start.assess_sst_fog_risk(9.9) == "very_high"


def test_sst_just_above_10c_is_high_fog_risk():
    assert start.assess_sst_fog_risk(10.1) == "high"


def test_sst_above_15c_with_warm_air_advection_is_medium_fog_risk():
    # SST 15.1°C alone -> low, but a >5°C warm-air-over-cold-sea gap still
    # flags medium advection-fog risk (ISLAND_METEOROLOGY_RESEARCH §7).
    assert start.assess_sst_fog_risk(15.1, air_temp=21.0) == "medium"


def test_sst_none_is_unknown():
    assert start.assess_sst_fog_risk(None) == "unknown"


@pytest.mark.parametrize("sst,expected_adjustment", [
    (14.9, -5),  # 'high' -> -5 (crosses the 15°C threshold into fog-risk territory)
    (15.1, 0),   # 'low'  -> 0  (just above the threshold, no warm-air advection given)
    (9.9, -5),   # 'very_high' -> -5 (same -5 as 'high'; no further penalty below 10°C)
])
def test_15c_threshold_crossing_changes_score_by_up_to_5_points(sst, expected_adjustment):
    """CLAUDE.md's own claim ("15℃を跨げば最大5点変わり得る") checked directly
    against _apply_local_risk_adjustments() -- the single function both
    get_forecast() and _compute_score_field() call for this adjustment --
    with every other input held at its risk-free baseline so only the SST
    term's effect on the final score is visible."""
    sst_fog_risk = start.assess_sst_fog_risk(sst)
    base_score = 70
    new_score, adjustments = start._apply_local_risk_adjustments(
        base_score,
        cape_risk={"risk": "none", "score_penalty": 0, "warning": None},
        fog_summary="low",
        foehn_hours=0.0,
        sst_fog_risk=sst_fog_risk,
    )
    assert adjustments["sst_fog_penalty"] == expected_adjustment
    assert new_score == base_score + expected_adjustment


def test_15c_threshold_crossing_is_exactly_5_points_different():
    """Direct before/after comparison for the task's own named pair
    (14.9°C vs 15.1°C): confirms the boundary is worth exactly 5 points,
    not accidentally more or less, with no other adjustment active."""
    low_score, _ = start._apply_local_risk_adjustments(
        70, cape_risk={"risk": "none", "score_penalty": 0, "warning": None},
        fog_summary="low", foehn_hours=0.0,
        sst_fog_risk=start.assess_sst_fog_risk(14.9),
    )
    high_score, _ = start._apply_local_risk_adjustments(
        70, cape_risk={"risk": "none", "score_penalty": 0, "warning": None},
        fog_summary="low", foehn_hours=0.0,
        sst_fog_risk=start.assess_sst_fog_risk(15.1),
    )
    assert high_score - low_score == 5
