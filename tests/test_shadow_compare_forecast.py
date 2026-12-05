"""
Unit tests for jobs/shadow_compare_forecast.py's deviation root-cause
classifier (code-review finding, 2026-12-05).

Background: the original _classify_possible_causes() logic (inlined in
main()) attributed EVERY comparison with any deviation to the known
candidate causes (prefetch-vs-live time skew, elevation-source difference)
unconditionally -- a possible cause existing in principle is not evidence
it explains a GIVEN deviation's actual size. That made main()'s
`unexplained` filter unreachable: the script would report success with
zero unexplained deviations even if every drying_score diverged wildly due
to an actual computation bug. These tests pin the fixed behavior: a
deviation is only classified as "possibly explained" when every deviating
numeric field's magnitude is within a small, documented tolerance, and any
categorical (exact-field) mismatch is always left unexplained.

Run from project root:
    python -m pytest tests/test_shadow_compare_forecast.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "jobs"))

import shadow_compare_forecast as scf  # noqa: E402  (jobs/shadow_compare_forecast.py)


def test_small_numeric_deviation_is_classified_as_explained():
    causes = scf._classify_possible_causes(
        {"drying_score": 3, "wind_speed": 0.5}, [], elevation_source_may_differ=True,
    )
    assert "prefetch_vs_live_time_skew" in causes
    assert "elevation_source_difference" in causes


def test_large_numeric_deviation_stays_unexplained():
    """A drying_score deviation far outside the tolerance table must NOT be
    waved through just because a candidate cause exists in principle --
    this is the exact bug being fixed."""
    causes = scf._classify_possible_causes(
        {"drying_score": 55}, [], elevation_source_may_differ=True,
    )
    assert causes == []


def test_field_outside_tolerance_table_stays_unexplained():
    """A numeric field this script compares but has no documented
    tolerance for (e.g. sea_surface_temperature) must default to
    unexplained for ANY nonzero deviation, not be silently waved through."""
    causes = scf._classify_possible_causes(
        {"sea_surface_temperature": 0.1}, [], elevation_source_may_differ=True,
    )
    assert causes == []


def test_any_exact_mismatch_is_always_unexplained_even_with_no_numeric_deviation():
    """A categorical field flipping (suitability/fog_risk_summary/
    sst_fog_risk) is never auto-attributed to elevation/time-skew, even
    when every numeric field matched exactly."""
    causes = scf._classify_possible_causes({}, ["suitability"], elevation_source_may_differ=True)
    assert causes == []


def test_exact_mismatch_wins_over_an_otherwise_small_numeric_deviation():
    causes = scf._classify_possible_causes(
        {"drying_score": 2}, ["fog_risk_summary"], elevation_source_may_differ=True,
    )
    assert causes == []


def test_no_deviation_at_all_returns_no_causes():
    causes = scf._classify_possible_causes({}, [], elevation_source_may_differ=True)
    assert causes == []


def test_elevation_cause_omitted_when_spot_is_on_enhanced_prefetch_path():
    causes = scf._classify_possible_causes(
        {"drying_score": 3}, [], elevation_source_may_differ=False,
    )
    assert causes == ["prefetch_vs_live_time_skew"]
    assert "elevation_source_difference" not in causes


def test_main_reports_unexplained_when_deviation_exceeds_tolerance(monkeypatch):
    """End-to-end check of main()'s own unexplained-deviation gate: a
    sample comparison with an out-of-tolerance drying_score deviation must
    make main() return a nonzero exit code (per the task's own "don't
    proceed to Step 3b while unexplained deviations remain" instruction)."""
    spot = {"name": "H_1631_1434", "lat": 45.1631, "lon": 141.1434, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(scf.cfore, "load_spots", lambda: [spot])
    monkeypatch.setattr(scf.omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        scf.omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], {"reason": "hit", "age_minutes": 5}),
    )
    monkeypatch.setattr(scf.omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(scf.omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(scf.omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(scf.start, "_enhanced_prefetch_enabled", lambda name: False)

    fake_day = {"daily_summary": {"drying_score": 90}}
    other_day = {"daily_summary": {"drying_score": 20}}  # 70-point gap, far outside tolerance
    monkeypatch.setattr(
        scf.cfore, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [fake_day]},
    )
    monkeypatch.setattr(
        scf, "_fetch_live",
        lambda lat, lon, name: {"forecasts": [other_day]},
    )

    exit_code = scf.main([])

    assert exit_code == 1
