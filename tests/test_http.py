import httpx
import pytest

from gridpipe.http import FetchError, fetch, make_client


def client_from(replies):
    """A client whose transport plays back `replies` in order and counts the calls."""
    calls = []

    def handler(request):
        calls.append(request)
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return make_client(httpx.MockTransport(handler)), calls


def ok():
    return httpx.Response(200, json={'data': []})


def test_retries_503_then_succeeds():
    client, calls = client_from([httpx.Response(503), ok()])
    waits = []
    response = fetch(client, 'https://example.test/x', sleep=waits.append)
    assert response.status == 200
    assert response.json() == {'data': []}
    assert len(calls) == 2
    assert waits == [1.0]


def test_honours_retry_after():
    client, _ = client_from([httpx.Response(429, headers={'Retry-After': '7'}), ok()])
    waits = []
    fetch(client, 'https://example.test/x', sleep=waits.append)
    assert waits == [7.0]


def test_retry_after_is_capped():
    client, _ = client_from([httpx.Response(429, headers={'Retry-After': '3600'}), ok()])
    waits = []
    fetch(client, 'https://example.test/x', sleep=waits.append)
    assert waits == [60.0]


def test_404_is_not_retried():
    client, calls = client_from([httpx.Response(404)])
    with pytest.raises(FetchError) as info:
        fetch(client, 'https://example.test/x', sleep=lambda _: None)
    assert len(calls) == 1
    assert info.value.status == 404


def test_gives_up_after_four_attempts_with_doubling_waits():
    client, calls = client_from([httpx.Response(500)] * 4)
    waits = []
    with pytest.raises(FetchError, match='after 4 attempts'):
        fetch(client, 'https://example.test/x', sleep=waits.append)
    assert len(calls) == 4
    assert waits == [1.0, 2.0, 4.0]


def test_timeout_is_retried():
    client, calls = client_from([httpx.ReadTimeout('slow'), ok()])
    assert fetch(client, 'https://example.test/x', sleep=lambda _: None).status == 200
    assert len(calls) == 2


def test_sends_query_parameters_and_user_agent():
    client, calls = client_from([ok()])
    fetch(client, 'https://example.test/x', {'format': 'json'}, sleep=lambda _: None)
    assert calls[0].url.params['format'] == 'json'
    assert calls[0].headers['User-Agent'].startswith('gb-grid-pipeline')
