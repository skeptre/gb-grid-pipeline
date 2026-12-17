import json

import httpx
import psycopg
import pytest

from gridpipe.errors import CATEGORIES, SENTENCES, categorise
from gridpipe.http import FetchError
from gridpipe.sources import PayloadError

AzureError = type('ServiceRequestError', (Exception,), {'__module__': 'azure.core.exceptions'})


@pytest.mark.parametrize(
    ('exc', 'stage', 'expected'),
    [
        (KeyboardInterrupt(), None, 'interrupted'),
        (psycopg.OperationalError('x'), None, 'database'),
        (FetchError('HTTP 500'), None, 'api_error'),
        (httpx.ConnectError('x'), None, 'api_error'),
        (PayloadError('no data key'), None, 'bad_response'),
        (json.JSONDecodeError('x', '', 0), None, 'bad_response'),
        (AzureError('x'), None, 'storage'),
        (KeyError('x'), 'bad_response', 'bad_response'),
        (ValueError('x'), None, 'other'),
        # The type of the error wins over the stage it happened in.
        (psycopg.OperationalError('x'), 'storage', 'database'),
    ],
)
def test_categorise(exc, stage, expected):
    assert categorise(exc, stage) == expected


def test_every_category_has_a_sentence():
    assert set(SENTENCES) == set(CATEGORIES)
    assert 'gap' in CATEGORIES
    assert all(sentence and not sentence.endswith('.') for sentence in SENTENCES.values())
