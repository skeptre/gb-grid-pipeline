"""A fixed category for every error a run records.

The category is decided from the type of the exception, at the moment it
happens, and is stored in the run's error_message as `<part> [<category>]: ...`.
The public status page publishes only the part and the category, never the
error text (which can name servers, URLs or data). Each category has one
fixed sentence for the page.
"""
from __future__ import annotations

import json

import httpx
import psycopg

from gridpipe.http import FetchError
from gridpipe.sources.base import PayloadError

# category -> the sentence the page uses (no full stop; the page adds it)
SENTENCES: dict[str, str] = {
    'interrupted': 'the run was stopped before it finished',
    'database': 'the database could not be reached or refused the data',
    'api_error': 'the data service did not answer, or answered with an error',
    'bad_response': 'the data service sent data in a shape the pipeline does not understand',
    'storage': 'the raw response could not be saved',
    'gap': 'no new data for 14 days, so older data needs a backfill',
    'other': 'an unexpected error',
}
CATEGORIES = tuple(SENTENCES)


def categorise(exc: BaseException, stage: str | None = None) -> str:
    """The category of an error. The first rule that matches wins.

    `stage` is the step the pipeline was in when it failed ('api_error',
    'storage', 'bad_response' or 'database'). It only decides for an error whose
    type says nothing (for example an OSError while saving a file).
    """
    if isinstance(exc, KeyboardInterrupt):
        return 'interrupted'
    if isinstance(exc, psycopg.Error):
        return 'database'
    if isinstance(exc, FetchError | httpx.HTTPError):
        return 'api_error'
    if isinstance(exc, PayloadError | json.JSONDecodeError):
        return 'bad_response'
    if type(exc).__module__.split('.')[0] == 'azure':  # no azure import needed
        return 'storage'
    if stage in CATEGORIES:
        return stage
    return 'other'
