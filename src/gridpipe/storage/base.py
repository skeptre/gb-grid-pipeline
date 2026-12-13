"""Where raw API responses are kept.

Every response is saved, gzip-compressed, before anything is loaded into the
database. If a load goes wrong, the exact bytes the API sent are still there
and can be loaded again with `gridpipe replay`.
"""
from __future__ import annotations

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
