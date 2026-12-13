"""Download real API responses into tests/fixtures/.

The tests run on these recorded samples, so they never call the live APIs.
Run it again to refresh the samples:

    python scripts/record_samples.py

It uses only the standard library, so it runs anywhere Python 3.11 runs.
The record-samples workflow runs it on GitHub when this file changes.
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

ELEXON = 'https://data.elexon.co.uk/bmrs/api/v1'
CARBON = 'https://api.carbonintensity.org.uk'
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
}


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
        except Exception as exc:  # noqa: BLE001 - any failure is retried, then reported
            if attempt == 4:
                raise RuntimeError(f'{url} failed: {exc}') from exc
            time.sleep(2 ** attempt)
    raise AssertionError('unreachable')


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, url in SAMPLES.items():
        payload = download(url)
        rows = payload.get('data', []) if isinstance(payload, dict) else payload
        (OUT / name).write_text(json.dumps(payload, indent=1) + '\n', encoding='utf-8')
        print(f'{name}: {len(rows)} records')
    return 0


if __name__ == '__main__':
    sys.exit(main())
