"""scripts/record_samples.py with the network faked.

The recorder runs on GitHub (record-samples workflow). These tests make sure
it never rewrites a fixture that already exists, filters the swagger file
correctly, and fails loudly (and writes nothing) when a download fails.
"""
import importlib.util
import io
import urllib.error

import pytest

from tests.conftest import FIXTURES, REPO_ROOT

NEW_FILES = {
    'mid_2026-12-09.json',
    'mid_2026-10-25.json',
    'mid_2026-03-29.json',
    'elexon_swagger_excerpt.json',
}


@pytest.fixture
def rec(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        'record_samples_under_test', REPO_ROOT / 'scripts' / 'record_samples.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'OUT', tmp_path)
    monkeypatch.setattr(module.time, 'sleep', lambda s: None)
    return module


def fake_swagger():
    return {
        'openapi': '3.0.1',
        'info': {'title': 'fake'},
        'paths': {
            '/datasets/MID': {'get': {'responses': {'200': {'content': {'application/json': {
                'schema': {'$ref': '#/components/schemas/MidResponse'}}}}}}},
            '/balancing/settlement/system-prices/{settlementDate}': {'get': {'responses': {'200': {
                'content': {'application/json': {
                    'schema': {'$ref': '#/components/schemas/Prices'}}}}}}},
            '/datasets/FUELHH': {'get': {'responses': {'200': {'content': {'application/json': {
                'schema': {'$ref': '#/components/schemas/Unrelated'}}}}}}},
        },
        'components': {'schemas': {
            'MidResponse': {'type': 'object', 'properties': {
                'data': {'type': 'array', 'items': {'$ref': '#/components/schemas/MidRow'}}}},
            'MidRow': {'type': 'object', 'properties': {
                'provider': {'$ref': '#/components/schemas/Provider'}}},
            'Provider': {'type': 'string', 'enum': ['A', 'B']},
            'Prices': {'type': 'object', 'properties': {
                'self': {'$ref': '#/components/schemas/Prices'},
                'row': {'$ref': '#/components/schemas/PriceRow'}}},
            'PriceRow': {'type': 'number'},
            'Unrelated': {'type': 'object'},
            'AlsoUnrelated': {'$ref': '#/components/schemas/Unrelated'},
        }},
    }


def patch_download(rec, monkeypatch, calls):
    def fake(url):
        calls.append(url)
        if url.endswith('swagger.json'):
            return fake_swagger()
        return {'data': [{'x': 1}]}
    monkeypatch.setattr(rec, 'download', fake)


def names_fetched(rec, calls):
    by_url = {rec.url_of(n): n for n in rec.SAMPLES}
    return {by_url[u] for u in calls}


def test_existing_files_are_not_fetched(rec, monkeypatch, tmp_path):
    for name in rec.SAMPLES:
        if name not in NEW_FILES:
            (tmp_path / name).write_text('KEEP', encoding='utf-8')
    calls = []
    patch_download(rec, monkeypatch, calls)
    assert rec.main([]) == 0
    assert names_fetched(rec, calls) == NEW_FILES
    for name in rec.SAMPLES:
        if name not in NEW_FILES:
            assert (tmp_path / name).read_text(encoding='utf-8') == 'KEEP'
    for name in NEW_FILES:
        assert (tmp_path / name).is_file()


def test_refresh_fetches_everything(rec, monkeypatch, tmp_path):
    for name in rec.SAMPLES:
        (tmp_path / name).write_text('OLD', encoding='utf-8')
    calls = []
    patch_download(rec, monkeypatch, calls)
    assert rec.main(['--refresh']) == 0
    assert names_fetched(rec, calls) == set(rec.SAMPLES)
    assert all((tmp_path / n).read_text(encoding='utf-8') != 'OLD' for n in rec.SAMPLES)


def test_only_fetches_one(rec, monkeypatch, tmp_path):
    calls = []
    patch_download(rec, monkeypatch, calls)
    assert rec.main(['--only', 'mid_2026-12-09.json']) == 0
    assert names_fetched(rec, calls) == {'mid_2026-12-09.json'}
    assert [p.name for p in tmp_path.iterdir()] == ['mid_2026-12-09.json']


def test_only_unknown_name_fails(rec, monkeypatch, tmp_path, capsys):
    calls = []
    patch_download(rec, monkeypatch, calls)
    assert rec.main(['--only', 'nope.json']) != 0
    assert calls == []
    assert 'nope.json' in capsys.readouterr().err


def test_dry_run_lists_names_and_fetches_nothing(rec, monkeypatch, tmp_path, capsys):
    (tmp_path / 'fuelhh_2026-12-09.json').write_text('KEEP', encoding='utf-8')
    calls = []
    patch_download(rec, monkeypatch, calls)
    assert rec.main(['--dry-run']) == 0
    assert calls == []
    out = capsys.readouterr().out.split()
    assert 'fuelhh_2026-12-09.json' not in out
    assert 'mid_2026-12-09.json' in out
    assert list(tmp_path.iterdir()) == [tmp_path / 'fuelhh_2026-12-09.json']


def test_with_real_fixtures_present_only_new_files_are_planned(rec, monkeypatch, capsys):
    """The case that matters on GitHub: the repo's fixtures are all there."""
    monkeypatch.setattr(rec, 'OUT', FIXTURES)
    existing = {p.name for p in FIXTURES.glob('*.json')}
    planned = set(rec.plan(out=FIXTURES))
    assert planned == NEW_FILES - existing
    assert not (planned & existing)


MID_RANGES = {
    'mid_2026-12-09.json': ('2026-12-09T00:00Z', '2026-12-10T00:00Z'),
    'mid_2026-10-25.json': ('2026-10-24T23:00Z', '2026-10-26T00:00Z'),
    'mid_2026-03-29.json': ('2026-03-29T00:00Z', '2026-03-29T23:00Z'),
}


def test_new_sample_urls(rec):
    base = 'https://data.elexon.co.uk/bmrs/api/v1/datasets/MID'
    for name, (start, end) in MID_RANGES.items():
        assert rec.url_of(name) == f'{base}?from={start}&to={end}&format=json'
        assert 'dataProviders' not in rec.url_of(name)
    swagger = 'https://data.elexon.co.uk/swagger/v1/swagger.json'
    assert rec.url_of('elexon_swagger_excerpt.json') == swagger


def test_excerpt_keeps_two_paths_and_referenced_schemas(rec):
    out = rec.excerpt_swagger(fake_swagger())
    assert set(out['paths']) == {
        '/datasets/MID', '/balancing/settlement/system-prices/{settlementDate}'}
    # nested $refs resolved: MidResponse -> MidRow -> Provider; Prices -> itself, PriceRow
    assert set(out['components']['schemas']) == {
        'MidResponse', 'MidRow', 'Provider', 'Prices', 'PriceRow'}
    assert out['openapi'] == '3.0.1'


def test_excerpt_missing_path_is_an_error(rec):
    doc = fake_swagger()
    del doc['paths']['/datasets/MID']
    with pytest.raises(RuntimeError, match='/datasets/MID'):
        rec.excerpt_swagger(doc)


def test_excerpt_dangling_ref_is_an_error(rec):
    doc = fake_swagger()
    del doc['components']['schemas']['Provider']
    with pytest.raises(RuntimeError, match='Provider'):
        rec.excerpt_swagger(doc)


def http_400(url):
    body = io.BytesIO(b'{"message":"Parameter from is invalid"} ' + b'x' * 5000)
    return urllib.error.HTTPError(url, 400, 'Bad Request', {}, body)


def test_http_error_prints_status_and_body_and_writes_nothing(rec, monkeypatch, tmp_path, capsys):
    def boom(request, timeout=None):
        raise http_400(request.full_url)
    monkeypatch.setattr(rec.urllib.request, 'urlopen', boom)
    assert rec.main([]) != 0
    err = capsys.readouterr().err
    assert '400' in err
    assert 'Parameter from is invalid' in err
    # the body is cut at 2,000 characters
    # (the prefix of the body is 40 characters, so 1,960 x's fit)
    assert 'x' * 1960 in err and 'x' * 1961 not in err
    assert list(tmp_path.iterdir()) == []


def test_one_failure_writes_no_file_at_all(rec, monkeypatch, tmp_path, capsys):
    def fake(url):
        if 'mid_' in url or 'from=2026-10-24' in url:
            raise RuntimeError(f'{url} failed: HTTP 400')
        if url.endswith('swagger.json'):
            return fake_swagger()
        return {'data': []}
    monkeypatch.setattr(rec, 'download', fake)
    assert rec.main([]) != 0
    assert list(tmp_path.iterdir()) == []


def test_4xx_is_not_retried(rec, monkeypatch):
    attempts = []
    def boom(request, timeout=None):
        attempts.append(1)
        raise http_400(request.full_url)
    monkeypatch.setattr(rec.urllib.request, 'urlopen', boom)
    with pytest.raises(RuntimeError):
        rec.download('https://example.test/x')
    assert len(attempts) == 1
