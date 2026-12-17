"""What every source has in common.

A source knows four things:
  1. which URL to ask for a given time window (`request`)
  2. how to turn the response into rows for its bronze table (`parse`)
  3. which columns identify a row (the key) and which hold its values
  4. how far back to look again each run, because figures get revised

A record that cannot be turned into a valid row is not dropped silently. It
becomes a Reject with a reason, and the loader puts it in ops.quarantine.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from gridpipe.timeutil import Window, parse_utc, period_start_utc, periods_in_day


class RecordError(Exception):
    """One record is invalid. `reason` is stored in ops.quarantine."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class PayloadError(Exception):
    """The whole response has the wrong shape. The batch fails, nothing loads."""


@dataclass(frozen=True)
class Reject:
    reason: str
    record: dict


@dataclass
class Parsed:
    rows: list[dict] = field(default_factory=list)
    rejects: list[Reject] = field(default_factory=list)
    identical_copies: int = 0  # records dropped because the same key came twice, same values


def record_hash(row: dict, fields: Sequence[str]) -> bytes:
    """sha256 of the row's values. Same values -> same hash -> not loaded twice."""
    values = [row[name] for name in fields]
    text = json.dumps(values, default=str, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(text.encode('utf-8')).digest()


@dataclass(frozen=True)
class Source:
    name: str
    api: str  # 'elexon' or 'carbon': picks the base URL
    table: str
    key_columns: tuple[str, ...]
    value_columns: tuple[str, ...]  # hashed: a change here is a new version
    extra_columns: tuple[str, ...]  # stored, but a change here is not a new version
    max_chunk: timedelta  # longest window asked for in one call
    lookback: timedelta  # how far before the last run to look again
    horizon: timedelta  # how far ahead of now to ask for (forecasts)
    build_request: Callable[[Window], tuple[str, dict[str, str]]]
    extract_records: Callable[[Any], list[dict]]
    parse_record: Callable[[dict], dict]
    # The column whose newest loaded value shows how far the data really goes.
    # None (forecasts): the watermark moves to the run time.
    progress_column: str | None = None

    @property
    def columns(self) -> tuple[str, ...]:
        return self.key_columns + self.value_columns + self.extra_columns

    def request(self, window: Window) -> tuple[str, dict[str, str]]:
        """Path (relative to the API base URL) and query parameters."""
        return self.build_request(window)

    def parse(self, payload: Any) -> Parsed:
        parsed = Parsed()
        originals: list[dict] = []  # the API record of each row, same order as parsed.rows
        for record in self.extract_records(payload):
            try:
                row = self.parse_record(record)
            except RecordError as exc:
                parsed.rejects.append(Reject(exc.reason, record))
                continue
            row['record_hash'] = record_hash(row, self.value_columns)
            parsed.rows.append(row)
            originals.append(record)
        self._resolve_duplicate_keys(parsed, originals)
        return parsed

    def _resolve_duplicate_keys(self, parsed: Parsed, originals: list[dict]) -> None:
        """One response must not hold a key twice with different values.

        Which copy is right would be a guess, so none is loaded: every copy
        goes to quarantine as 'duplicate_key' and the key keeps its previous
        version. Identical copies are harmless, so one row is kept.
        """
        hashes: dict[tuple, set[bytes]] = {}
        for row in parsed.rows:
            key = tuple(row[name] for name in self.key_columns)
            hashes.setdefault(key, set()).add(row['record_hash'])
        rows: list[dict] = []
        seen: set[tuple] = set()
        for row, original in zip(parsed.rows, originals, strict=True):
            key = tuple(row[name] for name in self.key_columns)
            if len(hashes[key]) > 1:
                parsed.rejects.append(Reject('duplicate_key', original))
            elif key not in seen:
                seen.add(key)
                rows.append(row)
            else:
                parsed.identical_copies += 1
        parsed.rows = rows


# ------------------------------------------------------------ field readers
#
# Each reader takes the API's own field name, so a reject reason points at the
# exact field in the response, for example 'bad_type:settlementPeriod'.


def _get(record: dict, name: str) -> Any:
    value = record.get(name)
    if value is None:
        raise RecordError(f'missing_field:{name}')
    return value


def read_int(record: dict, name: str, *, required: bool = True) -> int | None:
    value = record.get(name)
    if value is None:
        if required:
            raise RecordError(f'missing_field:{name}')
        return None
    if isinstance(value, bool):
        raise RecordError(f'bad_type:{name}')
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise RecordError(f'bad_type:{name}')


def read_float(record: dict, name: str) -> float:
    value = _get(record, name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RecordError(f'bad_type:{name}')
    return float(value)


def read_str(record: dict, name: str, *, required: bool = True) -> str | None:
    value = record.get(name)
    if value is None or value == '':
        if required:
            raise RecordError(f'missing_field:{name}')
        return None
    if not isinstance(value, str):
        raise RecordError(f'bad_type:{name}')
    return value


def read_date(record: dict, name: str) -> date:
    value = _get(record, name)
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise RecordError(f'bad_type:{name}') from None


def read_utc(record: dict, name: str, *, required: bool = True) -> datetime | None:
    value = record.get(name)
    if value is None:
        if required:
            raise RecordError(f'missing_field:{name}')
        return None
    try:
        return parse_utc(value)
    except (AttributeError, TypeError, ValueError):
        raise RecordError(f'bad_type:{name}') from None


def check_period(settlement_date: date, period: int, start_time: datetime) -> None:
    """The period must exist on that date, and start when the rules say."""
    if not 1 <= period <= periods_in_day(settlement_date):
        raise RecordError('period_out_of_range')
    if start_time != period_start_utc(settlement_date, period):
        raise RecordError('period_time_mismatch')


def elexon_records(payload: Any) -> list[dict]:
    """Elexon wraps rows as {"data": [...]} (demand also adds "metadata")."""
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
        raise PayloadError('expected a JSON object with a "data" list')
    return [record for record in payload['data'] if isinstance(record, dict)]
