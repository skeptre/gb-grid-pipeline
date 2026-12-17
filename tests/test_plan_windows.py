from datetime import UTC, datetime, timedelta

from gridpipe.ingest import plan_windows
from gridpipe.sources import SOURCES

NOW = datetime(2026, 12, 13, 5, 17, tzinfo=UTC)


def span(windows):
    return windows[0].start, windows[-1].end


def test_first_run_goes_back_9_days():
    windows, gap = plan_windows(SOURCES['fuelhh'], None, NOW)
    assert span(windows) == (NOW - timedelta(days=9), NOW)
    assert gap is False


def test_normal_run_looks_back_from_the_watermark():
    high_water = NOW - timedelta(hours=1)
    windows, _ = plan_windows(SOURCES['fuelhh'], high_water, NOW)
    assert span(windows) == (high_water - timedelta(days=7), NOW)
    windows, _ = plan_windows(SOURCES['freq'], high_water, NOW)
    assert span(windows) == (high_water - timedelta(hours=1), NOW)


def test_generation_and_demand_look_back_7_days_at_any_hour():
    for hour in (2, 5):
        at = datetime(2026, 12, 13, hour, 17, tzinfo=UTC)
        high_water = at - timedelta(hours=1)
        for name in ('fuelhh', 'demand'):
            windows, _ = plan_windows(SOURCES[name], high_water, at)
            assert windows[0].start == high_water - timedelta(days=7)
        windows, _ = plan_windows(SOURCES['freq'], high_water, at)  # short look-back stays
        assert windows[0].start == high_water - timedelta(hours=1)


def test_long_outage_is_capped_at_14_days_and_flagged():
    windows, gap = plan_windows(SOURCES['demand'], NOW - timedelta(days=20), NOW)
    assert windows[0].start == NOW - timedelta(days=14)
    assert gap is True


def test_a_7_to_14_day_outage_is_not_a_gap():
    windows, gap = plan_windows(SOURCES['fuelhh'], NOW - timedelta(days=10), NOW)
    assert windows[0].start == NOW - timedelta(days=14)  # the look-back is capped, not a gap
    assert gap is False


def test_the_gap_boundary_is_exactly_14_days():
    windows, gap = plan_windows(SOURCES['freq'], NOW - timedelta(days=14), NOW)
    assert gap is False
    windows, gap = plan_windows(SOURCES['freq'], NOW - timedelta(days=14, minutes=1), NOW)
    assert gap is True


def test_carbon_asks_96_hours_ahead():
    windows, _ = plan_windows(SOURCES['carbon_regional'], NOW - timedelta(hours=1), NOW)
    assert windows[-1].end == NOW + timedelta(hours=96)


def test_chunks_never_exceed_the_source_maximum():
    for source in SOURCES.values():
        windows, _ = plan_windows(source, NOW - timedelta(days=10), NOW)
        assert all(w.end - w.start <= source.max_chunk for w in windows)
        assert all(a.end == b.start for a, b in zip(windows, windows[1:], strict=False))
