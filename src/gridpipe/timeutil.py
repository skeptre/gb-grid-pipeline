"""Time rules for the GB electricity market.

The market splits each UK local day into half-hour "settlement periods",
numbered from 1 at local midnight. A normal day has 48. When the clocks go
forward (last Sunday of March) the day has 46. When they go back (last
Sunday of October) it has 50.

So period n starts at local midnight, written in UTC, plus (n - 1) x 30 min.
All times in this project are stored in UTC.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

LONDON = ZoneInfo('Europe/London')
HALF_HOUR = timedelta(minutes=30)


def london_midnight_utc(d: date) -> datetime:
    """Midnight at the start of UK local day d, as a UTC time."""
    # Midnight always exists exactly once in the UK: clocks change at 01:00 or 02:00.
    return datetime(d.year, d.month, d.day, tzinfo=LONDON).astimezone(UTC)


def periods_in_day(d: date) -> int:
    """46, 48 or 50: the number of half hours in UK local day d."""
    length = london_midnight_utc(d + timedelta(days=1)) - london_midnight_utc(d)
    return int(length / HALF_HOUR)


def period_start_utc(d: date, period: int) -> datetime:
    """UTC start time of settlement period `period` on settlement date d."""
    count = periods_in_day(d)
    if not 1 <= period <= count:
        raise ValueError(f'period {period} is outside 1..{count} for {d}')
    return london_midnight_utc(d) + (period - 1) * HALF_HOUR


def london_dates(start: datetime, end: datetime) -> list[date]:
    """Every UK local date touched by the time range start..end (inclusive)."""
    first = start.astimezone(LONDON).date()
    last = end.astimezone(LONDON).date()
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


@dataclass(frozen=True)
class Window:
    """A time range to fetch, in UTC. Both ends are included."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError('Window times must include a time zone')
        if self.start > self.end:
            raise ValueError(f'Window start {self.start} is after its end {self.end}')


def split_window(window: Window, max_chunk: timedelta) -> list[Window]:
    """Cut a window into consecutive pieces no longer than max_chunk."""
    if max_chunk <= timedelta(0):
        raise ValueError('max_chunk must be positive')
    pieces: list[Window] = []
    start = window.start
    while start < window.end:
        end = min(start + max_chunk, window.end)
        pieces.append(Window(start, end))
        start = end
    return pieces or [window]


def parse_utc(text: str) -> datetime:
    """'2026-12-09T00:00Z' or '2026-12-09T00:00:00Z' -> an aware UTC datetime."""
    value = text.strip()
    if value.endswith(('Z', 'z')):
        value = value[:-1] + '+00:00'
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f'{text!r} has no time zone')
    return parsed.astimezone(UTC)


def to_utc_z(moment: datetime) -> str:
    """An aware datetime -> '2026-12-09T00:00:00Z'."""
    return moment.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
