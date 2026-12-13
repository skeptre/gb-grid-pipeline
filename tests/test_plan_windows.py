from datetime import UTC, datetime, timedelta

from gridpipe.ingest import plan_windows
from gridpipe.sources import SOURCES

NOW = datetime(2026, 12, 13, 5, 17, tzinfo=UTC)


def span(windows):
    return windows[0].start, windows[-1].end


def test_first_run_goes_back_48_hours():
    windows, gap = plan_windows(SOURCES['fuelhh'], None, NOW)
    assert span(windows) == (NOW - timedelta(hours=48), NOW)
    assert gap is False


def test_normal_run_looks_back_from_the_watermark():
    high_water = NOW - timedelta(hours=1)
    windows, _ = plan_windows(SOURCES['fuelhh'], high_water, NOW)
    assert span(windows) == (high_water - timedelta(hours=24), NOW)
    windows, _ = plan_windows(SOURCES['freq'], high_water, NOW)
    assert span(windows) == (high_water - timedelta(hours=1), NOW)


def test_the_02_utc_run_uses_the_deep_look_back():
    at_two = datetime(2026, 12, 13, 2, 17, tzinfo=UTC)
    high_water = at_two - timedelta(hours=1)
    windows, _ = plan_windows(SOURCES['fuelhh'], high_water, at_two)
    assert windows[0].start == high_water - timedelta(days=7)
    windows, _ = plan_windows(SOURCES['freq'], high_water, at_two)  # no deep look-back
    assert windows[0].start == high_water - timedelta(hours=1)


def test_long_outage_is_capped_at_14_days_and_flagged():
    windows, gap = plan_windows(SOURCES['demand'], NOW - timedelta(days=20), NOW)
    assert windows[0].start == NOW - timedelta(days=14)
    assert gap is True


def test_carbon_asks_96_hours_ahead():
    windows, _ = plan_windows(SOURCES['carbon_regional'], NOW - timedelta(hours=1), NOW)
    assert windows[-1].end == NOW + timedelta(hours=96)


def test_chunks_never_exceed_the_source_maximum():
    for source in SOURCES.values():
        windows, _ = plan_windows(source, NOW - timedelta(days=10), NOW)
        assert all(w.end - w.start <= source.max_chunk for w in windows)
        assert all(a.end == b.start for a, b in zip(windows, windows[1:], strict=False))
