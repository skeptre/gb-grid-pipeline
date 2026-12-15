"""Download real API responses into tests/fixtures/.

The tests run on these recorded samples, so they never call the live APIs.
Files that already exist are skipped, so a run never changes a fixture the
tests depend on. Options:

    python scripts/record_samples.py                 # fetch only missing files
    python scripts/record_samples.py --refresh       # fetch everything again
    python scripts/record_samples.py --only NAME     # one file
    python scripts/record_samples.py --dry-run       # print the names, fetch nothing

If any download fails, nothing is written and the exit code is not 0, so the
workflow commits nothing broken.

It uses only the standard library, so it runs anywhere Python 3.11 runs.
The record-samples workflow runs it on GitHub when started by hand.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ELEXON = 'https://data.elexon.co.uk/bmrs/api/v1'
CARBON = 'https://api.carbonintensity.org.uk'
SWAGGER_URL = 'https://data.elexon.co.uk/swagger/v1/swagger.json'
OUT = Path(__file__).resolve().parents[1] / 'tests' / 'fixtures'

# file name -> URL. Dates chosen on purpose:
#   2026-12-09  a normal winter day (48 settlement periods)
#   2026-10-25  clocks went back (50 periods)
#   2026-03-29  clocks went forward (46 periods)
SAMPLES = {
    'fuelhh_2026-12-09.json':
        f'{ELEXON}/datasets/FUELHH?settlementDateFrom=2026-12-09&settlementDateTo=2026-12-09&format=json',
    'fuelhh_wind_2026-10-25.json':
        f'{ELEXON}/datasets/FUELHH?settlementDateFrom=2026-10-25&settlementDateTo=2026-10-25&fuelType=WIND&format=json',
    'fuelhh_wind_2026-03-29.json':
        f'{ELEXON}/datasets/FUELHH?settlementDateFrom=2026-03-29&settlementDateTo=2026-03-29&fuelType=WIND&format=json',
    'demand_2026-12-09.json':
        f'{ELEXON}/demand/outturn?settlementDateFrom=2026-12-09&settlementDateTo=2026-12-09&format=json',
    'demand_2026-10-25.json':
        f'{ELEXON}/demand/outturn?settlementDateFrom=2026-10-25&settlementDateTo=2026-10-25&format=json',
    'demand_2026-03-29.json':
        f'{ELEXON}/demand/outturn?settlementDateFrom=2026-03-29&settlementDateTo=2026-03-29&format=json',
    'windfor_2026-12-12T00_12.json':
        f'{ELEXON}/datasets/WINDFOR?publishDateTimeFrom=2026-12-12T00:00:00Z'
        f'&publishDateTimeTo=2026-12-12T12:00:00Z&format=json',
    'freq_2026-12-12T00_01.json':
        f'{ELEXON}/datasets/FREQ?measurementDateTimeFrom=2026-12-12T00:00:00Z'
        f'&measurementDateTimeTo=2026-12-12T01:00:00Z&format=json',
    'carbon_regional_2026-12-09T00_02.json':
        f'{CARBON}/regional/intensity/2026-12-09T00:00Z/2026-12-09T02:00Z',
    # MID (market index price). No dataProviders filter: both providers come back.
    # Ends follow UK midnight in UTC.
    'mid_2026-12-09.json':
        f'{ELEXON}/datasets/MID?from=2026-12-09T00:00Z&to=2026-12-10T00:00Z&format=json',
    'mid_2026-10-25.json':
        f'{ELEXON}/datasets/MID?from=2026-10-24T23:00Z&to=2026-10-26T00:00Z&format=json',
    'mid_2026-03-29.json':
        f'{ELEXON}/datasets/MID?from=2026-03-29T00:00Z&to=2026-03-29T23:00Z&format=json',
    'elexon_swagger_excerpt.json': SWAGGER_URL,
}

# Paths kept from the swagger file (plus every schema they reference).
SWAGGER_KEEP = (
    '/datasets/MID',
    '/balancing/settlement/system-prices/{settlementDate}',
)


def url_of(name: str) -> str:
    return SAMPLES[name]


def download(url: str) -> object:
    request = urllib.request.Request(
        url,
        headers={
            'Accept': 'application/json',
            'User-Agent': 'gb-grid-pipeline (+https://github.com/skeptre/gb-grid-pipeline)',
        },
    )
    for attempt in range(1, 5):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='replace')[:2000]
            message = f'{url} failed: HTTP {exc.code} {exc.reason}\n{body}'
            # A 4xx will not fix itself (except 429), so do not retry it.
            if 400 <= exc.code < 500 and exc.code != 429 or attempt == 4:
                raise RuntimeError(message) from exc
            time.sleep(2 ** attempt)
        except Exception as exc:  # noqa: BLE001 - any failure is retried, then reported
            if attempt == 4:
                raise RuntimeError(f'{url} failed: {exc}') from exc
            time.sleep(2 ** attempt)
    raise AssertionError('unreachable')


def _resolve(doc: dict, ref: str) -> object:
    if not ref.startswith('#/'):
        raise RuntimeError(f'unsupported $ref {ref}')
    node: object = doc
    for part in ref[2:].split('/'):
        if not isinstance(node, dict) or part not in node:
            raise RuntimeError(f'dangling $ref {ref}')
        node = node[part]
    return node


def _collect_refs(node: object, found: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == '$ref' and isinstance(value, str):
                found.add(value)
            else:
                _collect_refs(value, found)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, found)


def excerpt_swagger(doc: dict) -> dict:
    """Keep only SWAGGER_KEEP paths and every object they reference, recursively."""
    paths = {}
    for path in SWAGGER_KEEP:
        if path not in doc.get('paths', {}):
            raise RuntimeError(f'swagger has no path {path}')
        paths[path] = doc['paths'][path]
    out = {key: doc[key] for key in ('openapi', 'info', 'servers') if key in doc}
    out['paths'] = paths
    seen: set[str] = set()
    todo: set[str] = set()
    _collect_refs(paths, todo)
    while todo:
        ref = todo.pop()
        if ref in seen:
            continue
        seen.add(ref)
        _collect_refs(_resolve(doc, ref), todo)
    for ref in sorted(seen):
        parts = ref[2:].split('/')
        target = out
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = _resolve(doc, ref)
    return out


POSTPROCESS = {'elexon_swagger_excerpt.json': excerpt_swagger}


def plan(only: str | None = None, refresh: bool = False, out: Path | None = None) -> list[str]:
    """Names to fetch: all (or --only), minus files that exist unless refresh."""
    out = OUT if out is None else out
    if only is not None and only not in SAMPLES:
        raise KeyError(only)
    names = [only] if only is not None else list(SAMPLES)
    return [n for n in names if refresh or not (out / n).exists()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--refresh', action='store_true', help='fetch files that already exist too')
    parser.add_argument('--only', metavar='NAME', help='fetch just this file')
    parser.add_argument('--dry-run', action='store_true', help='print the names to fetch and stop')
    args = parser.parse_args(argv)

    try:
        names = plan(args.only, args.refresh)
    except KeyError:
        print(f'unknown sample {args.only!r}; known: {", ".join(SAMPLES)}', file=sys.stderr)
        return 2
    skipped = [n for n in ([args.only] if args.only else SAMPLES) if n not in names]
    if args.dry_run:
        for name in names:
            print(name)
        return 0
    for name in skipped:
        print(f'{name}: exists, skipped')

    # Download everything first; write only if every download worked.
    results: dict[str, object] = {}
    failures = 0
    for name in names:
        try:
            payload = download(url_of(name))
            if name in POSTPROCESS:
                payload = POSTPROCESS[name](payload)
            results[name] = payload
        except Exception as exc:  # noqa: BLE001 - report every failure, then exit non-zero
            failures += 1
            print(f'{name}: FAILED: {exc}', file=sys.stderr)
    if failures:
        print(f'{failures} download(s) failed; nothing written.', file=sys.stderr)
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    for name, payload in results.items():
        (OUT / name).write_text(json.dumps(payload, indent=1) + '\n', encoding='utf-8')
        if name in POSTPROCESS:
            print(f'{name}: {len(payload["paths"])} paths')
        else:
            rows = payload.get('data', []) if isinstance(payload, dict) else payload
            print(f'{name}: {len(rows)} records')
    return 0


if __name__ == '__main__':
    sys.exit(main())
