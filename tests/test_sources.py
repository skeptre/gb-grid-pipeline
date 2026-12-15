"""Parsers, run on real responses recorded from the APIs (see scripts/record_samples.py)."""
import copy
from datetime import UTC, date, datetime

import pytest

from gridpipe.sources import SOURCES, PayloadError, record_hash
from gridpipe.timeutil import Window
from tests.conftest import fixture_json

FUELHH = SOURCES['fuelhh']
DEMAND = SOURCES['demand']
WINDFOR = SOURCES['windfor']
FREQ = SOURCES['freq']
CARBON = SOURCES['carbon_regional']


def periods(rows):
    return sorted({row['settlement_period'] for row in rows})


def test_fuelhh_normal_day():
    parsed = FUELHH.parse(fixture_json('fuelhh_2026-12-09.json'))
    assert parsed.rejects == []
    assert len(parsed.rows) == 960  # 20 fuel types x 48 periods
    assert periods(parsed.rows) == list(range(1, 49))
    assert len({row['fuel_type'] for row in parsed.rows}) == 20


def test_fuelhh_keeps_negative_interconnector_and_pumped_storage_flows():
    rows = FUELHH.parse(fixture_json('fuelhh_2026-12-09.json')).rows
    negative = {row['fuel_type'] for row in rows if row['generation_mw'] < 0}
    assert 'PS' in negative
    assert any(fuel.startswith('INT') for fuel in negative)


@pytest.mark.parametrize(
    ('name', 'count', 'first_start'),
    [
        ('fuelhh_wind_2026-10-25.json', 50, datetime(2026, 10, 24, 23, 0, tzinfo=UTC)),
        ('fuelhh_wind_2026-03-29.json', 46, datetime(2026, 3, 29, 0, 0, tzinfo=UTC)),
    ],
)
def test_fuelhh_clock_change_days(name, count, first_start):
    parsed = FUELHH.parse(fixture_json(name))
    assert parsed.rejects == []
    assert periods(parsed.rows) == list(range(1, count + 1))
    first = min(parsed.rows, key=lambda row: row['settlement_period'])
    assert first['start_time'] == first_start


@pytest.mark.parametrize(
    ('name', 'count'),
    [
        ('demand_2026-12-09.json', 48),
        ('demand_2026-10-25.json', 50),
        ('demand_2026-03-29.json', 46),
    ],
)
def test_demand(name, count):
    parsed = DEMAND.parse(fixture_json(name))
    assert parsed.rejects == []
    assert periods(parsed.rows) == list(range(1, count + 1))
    assert all(row['initial_demand_outturn_mw'] > 0 for row in parsed.rows)


def test_demand_missing_value_is_kept_as_null():
    payload = fixture_json('demand_2026-12-09.json')
    payload['data'][0]['initialTransmissionSystemDemandOutturn'] = None
    parsed = DEMAND.parse(payload)
    assert parsed.rejects == []
    assert parsed.rows[0]['initial_transmission_demand_outturn_mw'] is None


def test_windfor():
    parsed = WINDFOR.parse(fixture_json('windfor_2026-12-12T00_12.json'))
    assert parsed.rejects == []
    assert len(parsed.rows) == 365
    assert len({row['publish_time'] for row in parsed.rows}) == 5


def test_freq_one_hour_inclusive():
    parsed = FREQ.parse(fixture_json('freq_2026-12-12T00_01.json'))
    assert parsed.rejects == []
    assert len(parsed.rows) == 241  # every 15 s from 00:00:00 to 01:00:00, both included
    assert all(49 < row['frequency_hz'] < 51 for row in parsed.rows)


def test_carbon_regional():
    parsed = CARBON.parse(fixture_json('carbon_regional_2026-12-09T00_02.json'))
    assert parsed.rejects == []
    assert len(parsed.rows) == 5 * 18
    assert {row['region_id'] for row in parsed.rows} == set(range(1, 19))
    gb = next(row for row in parsed.rows if row['region_id'] == 18)
    assert {item['fuel'] for item in gb['generation_mix']} >= {'gas', 'wind', 'nuclear'}


def test_unknown_fuel_type_is_loaded_not_rejected():
    payload = fixture_json('fuelhh_wind_2026-10-25.json')
    payload['data'][0]['fuelType'] = 'INTNEW'
    parsed = FUELHH.parse(payload)
    assert parsed.rejects == []
    assert 'INTNEW' in {row['fuel_type'] for row in parsed.rows}


def _one_bad(source, payload, change):
    payload = copy.deepcopy(payload)
    change(payload['data'][0])
    parsed = source.parse(payload)
    assert len(parsed.rejects) == 1
    return parsed.rejects[0].reason


def test_reject_reasons():
    fuel = fixture_json('fuelhh_2026-12-09.json')
    assert _one_bad(FUELHH, fuel, lambda r: r.pop('generation')) == 'missing_field:generation'
    assert _one_bad(FUELHH, fuel, lambda r: r.update(generation='abc')) == 'bad_type:generation'
    assert (
        _one_bad(FUELHH, fuel, lambda r: r.update(settlementPeriod=49)) == 'period_out_of_range'
    )
    assert (
        _one_bad(FUELHH, fuel, lambda r: r.update(startTime='2026-12-09T05:00:00Z'))
        == 'period_time_mismatch'
    )
    freq = fixture_json('freq_2026-12-12T00_01.json')
    assert _one_bad(FREQ, freq, lambda r: r.update(frequency=0)) == 'implausible_value:frequency_hz'


def test_wrong_payload_shape_fails_the_batch():
    with pytest.raises(PayloadError):
        FUELHH.parse({'error': 'something'})
    with pytest.raises(PayloadError):
        CARBON.parse([])


def test_hash_changes_only_when_values_change():
    row = {'generation_mw': 100, 'start_time': datetime(2026, 1, 1, tzinfo=UTC)}
    same = dict(row)
    revised = dict(row, generation_mw=101)
    fields = ('generation_mw', 'start_time')
    assert record_hash(row, fields) == record_hash(same, fields)
    assert record_hash(row, fields) != record_hash(revised, fields)


def test_requests():
    window = Window(
        datetime(2026, 12, 9, 0, 0, tzinfo=UTC), datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
    )
    path, params = FUELHH.request(window)
    assert path == '/datasets/FUELHH'
    assert params == {
        'settlementDateFrom': '2026-12-09',
        'settlementDateTo': '2026-12-10',
        'format': 'json',
    }
    path, params = FREQ.request(window)
    assert params['measurementDateTimeFrom'] == '2026-12-09T00:00:00Z'
    path, params = CARBON.request(window)
    assert path == '/regional/intensity/2026-12-09T00:00Z/2026-12-10T01:00Z'
    assert params == {}


def test_settlement_dates_use_uk_local_dates():
    # 23:30 UTC on 30 June is already 1 July in London.
    window = Window(datetime(2026, 6, 30, 23, 30, tzinfo=UTC), datetime(2026, 7, 1, 1, tzinfo=UTC))
    _, params = DEMAND.request(window)
    assert params['settlementDateFrom'] == date(2026, 7, 1).isoformat()


def test_the_same_record_twice_in_one_response_keeps_one_row():
    payload = fixture_json('fuelhh_2026-12-09.json')
    payload['data'].append(copy.deepcopy(payload['data'][0]))
    parsed = FUELHH.parse(payload)
    assert len(parsed.rows) == 960
    assert parsed.rejects == []


def test_a_key_sent_twice_with_different_values_is_quarantined():
    payload = fixture_json('fuelhh_2026-12-09.json')
    twin = copy.deepcopy(payload['data'][0])
    twin['generation'] += 1
    payload['data'].append(twin)
    parsed = FUELHH.parse(payload)
    assert len(parsed.rows) == 959  # the key is left out completely
    assert [r.reason for r in parsed.rejects] == ['duplicate_key', 'duplicate_key']
    assert [r.record['generation'] for r in parsed.rejects] == [
        payload['data'][0]['generation'],
        twin['generation'],
    ]
    key = (payload['data'][0]['settlementDate'], payload['data'][0]['settlementPeriod'],
           payload['data'][0]['fuelType'])
    assert key not in {
        (r['settlement_date'].isoformat(), r['settlement_period'], r['fuel_type'])
        for r in parsed.rows
    }
