from datetime import UTC, date, datetime, timedelta

import pytest

from gridpipe.timeutil import (
    Window,
    london_dates,
    parse_utc,
    period_start_utc,
    periods_in_day,
    split_window,
)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(
    ('day', 'count'),
    [(date(2026, 3, 29), 46), (date(2026, 10, 25), 50), (date(2026, 12, 9), 48)],
)
def test_periods_in_day(day, count):
    assert periods_in_day(day) == count


@pytest.mark.parametrize(
    ('day', 'period', 'start'),
    [
        # Clocks go back: local midnight is still BST, so 23:00 UTC the day before.
        (date(2026, 10, 25), 1, utc(2026, 10, 24, 23, 0)),
        (date(2026, 10, 25), 3, utc(2026, 10, 25, 0, 0)),
        (date(2026, 10, 25), 50, utc(2026, 10, 25, 23, 30)),
        # Clocks go forward at 01:00 UTC; periods keep stepping 30 min in UTC.
        (date(2026, 3, 29), 1, utc(2026, 3, 29, 0, 0)),
        (date(2026, 3, 29), 3, utc(2026, 3, 29, 1, 0)),
        (date(2026, 3, 29), 46, utc(2026, 3, 29, 22, 30)),
        (date(2026, 12, 9), 48, utc(2026, 12, 9, 23, 30)),
    ],
)
def test_period_start_utc(day, period, start):
    assert period_start_utc(day, period) == start


@pytest.mark.parametrize(('day', 'period'), [(date(2026, 3, 29), 47), (date(2026, 12, 9), 0)])
def test_period_out_of_range(day, period):
    with pytest.raises(ValueError):
        period_start_utc(day, period)


def test_london_dates_cross_bst_midnight():
    # 23:30 UTC on 30 June is 00:30 on 1 July in London (BST).
    assert london_dates(utc(2026, 6, 30, 23, 30), utc(2026, 6, 30, 23, 45)) == [date(2026, 7, 1)]
    assert london_dates(utc(2026, 12, 9, 0, 0), utc(2026, 12, 11, 12, 0)) == [
        date(2026, 12, 9),
        date(2026, 12, 10),
        date(2026, 12, 11),
    ]


def test_split_window_pieces_cover_and_respect_max():
    window = Window(utc(2026, 12, 1), utc(2026, 12, 3, 12))
    pieces = split_window(window, timedelta(days=1))
    assert [p.start for p in pieces] == [utc(2026, 12, 1), utc(2026, 12, 2), utc(2026, 12, 3)]
    assert pieces[-1].end == utc(2026, 12, 3, 12)
    assert all(p.end - p.start <= timedelta(days=1) for p in pieces)


def test_split_window_zero_length_keeps_window():
    window = Window(utc(2026, 12, 1), utc(2026, 12, 1))
    assert split_window(window, timedelta(hours=1)) == [window]


def test_window_rejects_naive_and_backwards_times():
    with pytest.raises(ValueError):
        Window(datetime(2026, 1, 1), utc(2026, 1, 2))
    with pytest.raises(ValueError):
        Window(utc(2026, 1, 2), utc(2026, 1, 1))


@pytest.mark.parametrize(
    'text', ['2026-12-09T00:30Z', '2026-12-09T00:30:00Z', '2026-12-09T00:30:00+00:00']
)
def test_parse_utc_formats(text):
    assert parse_utc(text) == utc(2026, 12, 9, 0, 30)


def test_parse_utc_needs_a_time_zone():
    with pytest.raises(ValueError):
        parse_utc('2026-12-09T00:30:00')
