"""Fetch a URL, retrying the failures that usually go away on their own.

Retried: HTTP 429 (too many requests), any 5xx, timeouts and network
errors. Not retried: other 4xx, because asking again gets the same answer.

The wait doubles each time: 1 s, 2 s, 4 s. If the server sends Retry-After,
that wait is used instead (capped at 60 s).
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

USER_AGENT = 'gb-grid-pipeline (+https://github.com/skeptre/gb-grid-pipeline)'
MAX_RETRY_AFTER = 60.0


class FetchError(Exception):
    """The request failed, after any retries."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    url: str

    def json(self) -> Any:
        return json.loads(self.body)


def make_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        timeout=30.0,
        headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'},
        follow_redirects=True,
        transport=transport,
    )


def _should_retry(status: int) -> bool:
    return status == 429 or 500 <= status < 600


def _retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header. The HTTP-date form is ignored."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def fetch(
    client: httpx.Client,
    url: str,
    params: Mapping[str, str] | None = None,
    *,
    attempts: int = 4,
    base_delay: float = 1.0,
    sleep: Callable[[float], None] | None = None,
) -> Response:
    sleep = sleep or time.sleep
    last_problem = ''
    for attempt in range(1, attempts + 1):
        wait: float | None = None
        try:
            reply = client.get(url, params=params)
        except httpx.TransportError as exc:  # includes timeouts
            last_problem = type(exc).__name__
        else:
            if reply.status_code < 400:
                return Response(reply.status_code, reply.content, str(reply.url))
            last_problem = f'HTTP {reply.status_code}'
            if not _should_retry(reply.status_code):
                raise FetchError(f'{url} returned HTTP {reply.status_code}', reply.status_code)
            wait = _retry_after(reply.headers.get('Retry-After'))
        if attempt == attempts:
            break
        if wait is None:
            wait = base_delay * 2 ** (attempt - 1)
        sleep(min(wait, MAX_RETRY_AFTER))
    raise FetchError(f'{url} failed after {attempts} attempts ({last_problem})')
