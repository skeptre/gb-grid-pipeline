"""Where raw API responses are kept.

Every response is saved, gzip-compressed, before anything is loaded into the
database. If a load goes wrong, the exact bytes the API sent are still there
and can be loaded again with `gridpipe replay`.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Protocol

from gridpipe.timeutil import UTC, Window


class RawStore(Protocol):
    """Keys are forward-slash paths, for example 'fuelhh/2026/12/13/...json.gz'."""

    def put_bytes(self, key: str, data: bytes) -> None: ...

    def get_bytes(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...


def raw_key(source: str, fetched_at: datetime, window: Window) -> str:
    """Folder per fetch date, file name = fetch time + the window asked for."""
    fetched = fetched_at.astimezone(UTC)
    start = window.start.astimezone(UTC)
    end = window.end.astimezone(UTC)
    return (
        f'{source}/{fetched:%Y/%m/%d}/'
        f'{fetched:%H%M%S}_{start:%Y%m%dT%H%MZ}_{end:%Y%m%dT%H%MZ}.json.gz'
    )


# The end of a raw key written by raw_key(): .../yyyy/mm/dd/hhmmss_<start>_<end>.json(.gz)
# The slash may also be a backslash, so a Windows path from a downloaded
# folder works. A decompressed file (.json) keeps the same name.
_RAW_KEY_TIME = re.compile(
    r'(\d{4})[/\\](\d{2})[/\\](\d{2})[/\\](\d{2})(\d{2})(\d{2})'
    r'_\d{8}T\d{4}Z_\d{8}T\d{4}Z\.json(?:\.gz)?$',
    re.IGNORECASE,
)

# The folder just before the year, which is the source name in a raw key.
_RAW_KEY_SOURCE = re.compile(
    r'(?:^|[/\\])([^/\\]+)[/\\]\d{4}[/\\]\d{2}[/\\]\d{2}[/\\]\d{6}'
    r'_\d{8}T\d{4}Z_\d{8}T\d{4}Z\.json(?:\.gz)?$',
    re.IGNORECASE,
)


def fetched_at_from_key(key: str) -> datetime | None:
    """The fetch time that a raw key (or a file path ending like one) shows.

    Returns None when the name has no time in it, or when the date is
    impossible (for example 30 February).
    """
    match = _RAW_KEY_TIME.search(key)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    except ValueError:
        return None


def source_folder_from_key(key: str) -> str | None:
    """The folder before the year in a raw key or path ('fuelhh' in fuelhh/2026/12/...).

    None when the name does not look like a raw key, or has no folder before the year.
    """
    match = _RAW_KEY_SOURCE.search(key)
    return match.group(1) if match else None
