// Tests for the dashboard's calculations and wording (dashboard-core.js). Run by
// tests/test_dashboard_core.py with `node --test`. The core has no DOM, so it loads in a plain vm.
import test from 'node:test';
import assert from 'node:assert'; // loose deepEqual: values from the vm context have another Array prototype
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const code = fs.readFileSync(path.join(here, '../../src/gridpipe/status_page/dashboard-core.js'), 'utf8');
const C = vm.runInNewContext(code + '\n;DashboardCore');

const TODAY = '2026-12-15';
const REGIONS = [
  { id: 1, name: 'North Scotland', is_aggregate: false }, { id: 2, name: 'South Scotland', is_aggregate: false },
  { id: 18, name: 'GB', is_aggregate: true }, { id: 15, name: 'England', is_aggregate: true },
];
const file = (columns, rowsList) => ({ columns, rows: rowsList, attribution: [], changes: 'x' });
const HALF = ['settlement_date', 'demand_mw', 'total_generation_mw', 'wind_mw', 'gas_mw', 'nuclear_mw', 'renewable_mw', 'gb_carbon_gco2_kwh'];
const DAILY = ['settlement_date', 'periods_present', 'periods_expected', 'wind_share_pct', 'avg_gb_carbon_gco2_kwh', 'peak_demand_mw'];
const FREQ = ['period_start', 'min_hz', 'max_hz', 'readings', 'seconds_outside_operational_limits'];
const CARBON = ['forecast_date', 'region_id', 'avg_gco2_kwh', 'min_gco2_kwh', 'max_gco2_kwh', 'half_hours'];
const ERR = ['forecast_for_date', 'horizon_bucket', 'forecasts', 'mae_mw', 'bias_mw'];

const add = (date, n) => C.addDays(date, n);
const halfRows = (date, n, { carbon = 100, wind = 10000 } = {}) =>
  Array.from({ length: n }, () => [date, 27000, 30000, wind, 5000, 4000, wind + 2000, carbon]);

/* Days first..today. Every day but today has 48 periods, today has `todayPeriods`. */
function world({ first, todayPeriods = 17, carbon = () => 100, missing = [], incomplete = [], freqReadings = () => 5760, freqSecs = () => 0, extra = {} } = {}) {
  const dates = [];
  for (let d = first; d <= TODAY; d = add(d, 1)) dates.push(d);
  const half = [], daily = [], freq = [];
  for (const d of dates) {
    if (missing.includes(d)) continue;
    const n = d === TODAY ? todayPeriods : 48;
    half.push(...halfRows(d, n, { carbon: carbon(d) }));
    daily.push([d, n, 48, 33.3, carbon(d), 30000]);
    const readings = freqReadings(d);
    if (readings) freq.push([`${d}T12:00:00Z`, 49.9, 50.1, readings, freqSecs(d)]);
  }
  const meta = {
    schema_version: 1,
    days: {
      first, last_finished: add(TODAY, -1),
      today: { date: TODAY, periods_present: todayPeriods, periods_expected: 48 },
      incomplete, missing,
    },
    regions: REGIONS, files: [], attribution: [],
  };
  const files = { half: file(HALF, half), daily: file(DAILY, daily), freq: file(FREQ, freq), ...extra };
  return { meta, files, model: C.makeModel(meta, files) };
}

test('data that starts 3 days ago: the 90-day axis has 3 days, none missing, and the text says so', () => {
  const w = world({ first: '2026-12-13' });
  const days = C.buildDays(w.model, 90);
  assert.deepEqual(days.map(d => d.date), ['2026-12-13', '2026-12-14', '2026-12-15']);
  assert.ok(days.every(d => d.status !== 'missing'));
  const h = C.headline(days, 90, false);
  assert.match(h.title, /^Wind supplied \d+% of GB's metered generation in the 3 days since 13 Dec\.$/);
  assert.ok(!/90|last/.test(h.title));
  assert.ok(!/90|last/.test(C.altMix(days)));
});

test('a full range keeps the plain wording, and only days inside the data period can be missing', () => {
  const w = world({ first: '2026-09-01', missing: ['2026-11-02'] });
  const days = C.buildDays(w.model, 30);
  assert.equal(days.length, 30);
  assert.equal(C.headline(days, 30, false).title.endsWith('in the last 30 days.'), true);
  const long = C.buildDays(w.model, 90);
  assert.equal(long.length, 90);
  assert.equal(long.filter(d => d.status === 'missing').length, 1);
  assert.match(C.headline(long, 90, false).detail, /1 day with no data is left out\./);
  // Before the first day there is no day at all.
  const early = world({ first: '2026-12-01' });
  assert.equal(C.buildDays(early.model, 90).length, 15);
});

test('today alone, and no first day, give one day and never an outage', () => {
  const w = world({ first: TODAY });
  const days = C.buildDays(w.model, 30);
  assert.equal(days.length, 1);
  assert.match(C.headline(days, 30, false).title, /so far today\.$/);
  const none = C.makeModel({ ...w.meta, days: { ...w.meta.days, first: null } }, {});
  assert.equal(C.buildDays(none, 90).length, 1);
});

test('a day without a carbon forecast is left out of the carbon average, not counted as zero', () => {
  const w = world({ first: '2026-12-13', carbon: d => d === '2026-12-14' ? null : 200 });
  const days = C.buildDays(w.model, 30);
  const alt = C.altWindCarbon(days);
  assert.match(alt, /averaging 200 gCO2\/kWh, over the days that have a forecast/);
  const d14 = days.find(d => d.date === '2026-12-14');
  assert.equal(d14.carbon, null);
  assert.match(C.wcReadout(d14), /No carbon forecast for this day\./);
  assert.ok(!/not available/.test(C.wcReadout(d14)));
  assert.match(C.wcNote(d14), /No carbon forecast/);
  assert.match(C.headline(days, 30, false).detail, /carbon intensity averaged 200 gCO2/);
});

test('no NaN or "not available" sentence when a file is missing', () => {
  const w = world({ first: '2026-12-13', extra: {} });
  delete w.files.daily;
  const model = C.makeModel(w.meta, { half: w.files.half });
  const days = C.buildDays(model, 30);
  const h = C.headline(days, 30, false);
  assert.ok(!/NaN|not available|undefined/.test(h.title + h.detail));
  // No half-hourly file: no demand, no carbon clause.
  const noHalf = C.buildDays(C.makeModel(w.meta, { freq: w.files.freq }), 30);
  const h2 = C.headline(noHalf, 30, true);
  assert.equal(h2.title, 'Chart data is being updated.');
  assert.equal(C.num(NaN), 'not available');
  assert.equal(C.num(Infinity), 'not available');
  assert.equal(C.num(null), 'not available');
  assert.equal(C.num(1234.5, 1), '1,234.5');
  const noCarbon = world({ first: '2026-12-13', carbon: () => null });
  const h3 = C.headline(C.buildDays(noCarbon.model, 30), 30, false);
  assert.ok(!/NaN|carbon/.test(h3.detail), h3.detail);
});

test('one definition of the GB carbon average: all half hours, weighted by half hour', () => {
  // 13 Dec: 48 half hours at 100; 14 Dec: 2 half hours at 300. The mean of daily means would be 200.
  const half = [...halfRows('2026-12-13', 48, { carbon: 100 }), ...halfRows('2026-12-14', 2, { carbon: 300 })];
  const meta = world({ first: '2026-12-13' }).meta;
  const model = C.makeModel(meta, { half: file(HALF, half) });
  const days = C.buildDays(model, 30).filter(d => d.carbonN);
  assert.equal(C.gbCarbon(days), (48 * 100 + 2 * 300) / 50);
  assert.match(C.headline(C.buildDays(model, 30), 30, false).detail, /averaged 108 gCO2\/kWh/);
});

test('today counts only the half hours so far', () => {
  const w = world({ first: '2026-12-14', todayPeriods: 4, carbon: d => d === TODAY ? 300 : 100 });
  const today = C.buildDays(w.model, 7).find(d => d.status === 'today');
  assert.equal(today.carbonN, 4);
  assert.equal(today.carbon, 300);
  // Regional rows of today average the whole day's forecast, so chart 3 leaves today out and says so.
  const carbon = [];
  for (const date of ['2026-12-14', TODAY]) {
    carbon.push([date, 1, 120, 100, 150, 48], [date, 2, 80, 60, 90, 48], [date, 18, date === TODAY ? 999 : 100, 80, 130, 48]);
  }
  const model = C.makeModel(w.meta, { ...w.files, carbon: file(CARBON, carbon) });
  const st = C.regionStats(model, C.buildDays(model, 7));
  assert.equal(st.nd, 1);
  assert.equal(st.gb.avg, 100);
  assert.deepEqual(st.regions.map(r => r.name), ['South Scotland', 'North Scotland']);
  assert.match(C.regionReadout(st.regions[0], st), /On 14 Dec \(today is left out\)\./);
});

test('regional text names the number of finished days used, and a short span is not "90 days"', () => {
  const w = world({ first: '2026-12-10' });
  const carbon = [];
  for (let d = '2026-12-10'; d < TODAY; d = add(d, 1)) carbon.push([d, 1, 100, 90, 110, 48], [d, 2, 50, 40, 60, 48], [d, 18, 75, 60, 90, 48]);
  const model = C.makeModel(w.meta, { ...w.files, carbon: file(CARBON, carbon) });
  const days = C.buildDays(model, 90);
  const st = C.regionStats(model, days);
  assert.equal(st.nd, 5);
  assert.match(C.regionReadout(st.regions[0], st), /Over 5 finished days, 10 Dec to 14 Dec\./);
  assert.match(C.altRegions(st), /5 finished days/);
  assert.ok(!/90/.test(C.altRegions(st) + C.regionReadout(st.regions[0], st)));
});

test('wind forecast error says how many days it used', () => {
  const w = world({ first: '2026-12-13' });
  const err = [];
  for (const d of ['2026-12-13', '2026-12-14']) for (const [k] of C.BUCKETS) err.push([d, k, 24, 1000, -200]);
  const model = C.makeModel(w.meta, { ...w.files, err: file(ERR, err) });
  const st = C.errStats(model, C.buildDays(model, 90));
  assert.equal(st.nd, 2);
  assert.match(C.errReadout(st.per[0]), /48 hourly forecasts over 2 days\)/);
  assert.match(C.altErr(st), /over 2 days/);
  assert.match(C.errReadout(st.per[0]), /200 MW too low/);
});

test('frequency: a day is "all day" only when the readings cover the day', () => {
  const w = world({ first: '2026-12-12', freqReadings: d => d === '2026-12-13' ? 1440 : d === '2026-12-14' ? 0 : 5760 });
  const days = C.buildDays(w.model, 30);
  const by = date => days.find(d => d.date === date);
  assert.match(C.freqReadout(by('2026-12-12')), /^inside 49.8 to 50.2 Hz all day\./);
  const partial = C.freqReadout(by('2026-12-13'));
  assert.ok(!/all day/.test(partial), partial);
  assert.match(partial, /readings cover 25% of the day/);
  assert.equal(C.freqNote(by('2026-12-13')), 'Readings cover 25% of the day');
  assert.equal(C.freqReadout(by('2026-12-14')), 'No frequency data for this day.');
  assert.equal(C.freqNote(by('2026-12-14')), 'No data');
  const f = C.freqDays(days);
  assert.deepEqual(f.map(d => d.status), ['ok', 'incomplete', 'missing', 'today']);
  assert.ok(!/all day/.test(C.freqReadout(by(TODAY))));
  assert.match(C.freqReadout(by(TODAY)), /so far today/);
  assert.match(C.altFreq(f), /2 days have partial or no frequency readings\./);
});

test('frequency seconds are "about", from 15-second readings; the day length follows the clock change', () => {
  const w = world({ first: '2026-12-13', freqSecs: () => 60 });
  const day = C.buildDays(w.model, 30)[0];
  assert.match(C.freqReadout(day), /outside 49.8 to 50.2 Hz for about 60 seconds \(from 15-second readings\)/);
  const long = world({ first: '2026-12-13', freqSecs: () => 300 });
  assert.match(C.freqReadout(C.buildDays(long.model, 30)[0]), /about 5\.0 minutes/);
  // A 46-period day (spring clock change) with 46 x 120 readings is complete.
  const spring = world({ first: '2026-12-13' });
  spring.model.daily.get('2026-12-13').periods_expected = 46;
  spring.model.freqDay.get('2026-12-13').readings = 46 * 120;
  assert.equal(C.dayModel(spring.model, '2026-12-13').freqState, 'full');
});

test('the key says "Today: no data yet" when today has no periods', () => {
  const w = world({ first: '2026-12-14', todayPeriods: 0 });
  const days = C.buildDays(w.model, 30);
  const items = C.keyItems(days, C.freqDays(days));
  assert.deepEqual(items.find(i => i[0] === 'today'), ['today', 'Today: no data yet']);
  assert.equal(C.statusText(days[days.length - 1]), 'Today: no data yet.');
  const some = C.buildDays(world({ first: '2026-12-14' }).model, 30);
  assert.equal(C.keyItems(some, [])[0][1], 'Today so far (17 of 48 half hours)');
});

test('credits: meta first, then status.json, then the one line that is always true', () => {
  const a = { text: 'A' }, b = { text: 'B' };
  assert.deepEqual(C.credits({ attribution: [a] }, { attribution: [b] }, {}, false), [a]);
  assert.deepEqual(C.credits(null, { attribution: [b] }, {}, false), [b]);
  assert.deepEqual(C.credits(null, null, {}, false), [{ text: C.NOT_ENDORSED }]);
  assert.deepEqual(C.credits({ attribution: [a] }, null, { x: { attribution: [a, b] } }, true), [a, b]);
});

test('an unexpected meta shape throws, so the page can say it could not load', () => {
  assert.equal(C.SCHEMA_VERSION, 1);
  assert.throws(() => C.makeModel({ regions: [] }, {}));
});

/* ---- Weightings. These tests use uneven weights, so an unweighted shortcut gives another number. */

const lopsided = () => {
  // 13 Dec: 48 half hours, wind 10 000 of 30 000 MW (33.3%); 14 Dec: 2 half hours, wind 20 000 of 25 000 MW (80%).
  const half = [
    ...Array.from({ length: 48 }, () => ['2026-12-13', 27000, 30000, 10000, 5000, 4000, 12000, 100]),
    ...Array.from({ length: 2 }, () => ['2026-12-14', 20000, 25000, 20000, 1000, 1000, 21000, 300]),
  ];
  const daily = [['2026-12-13', 48, 48, 33.3, 999, 30000], ['2026-12-14', 2, 48, 80, 999, 25000]];
  const meta = world({ first: '2026-12-13' }).meta;
  const files = { half: file(HALF, half), daily: file(DAILY, daily) };
  return { meta, files, model: C.makeModel(meta, files) };
};

test('the headline and the chart 2 text use one wind share: all wind over all generation', () => {
  const w = lopsided();
  const days = C.buildDays(w.model, 30);
  // (48 x 10 000 + 2 x 20 000) / (48 x 30 000 + 2 x 25 000) = 520 000 / 1 490 000 = 34.9%; a mean of daily shares is 56.7%.
  assert.equal(Math.round(C.windShare(days) * 10) / 10, 34.9);
  assert.match(C.headline(days, 30, false).title, /Wind supplied 35% of/);
  assert.match(C.altWindCarbon(days), /averaging 35%/);
});

test('regional averages are weighted by half hours', () => {
  const w = lopsided();
  const carbon = [['2026-12-13', 1, 100, 90, 110, 48], ['2026-12-14', 1, 300, 280, 320, 2], ['2026-12-13', 18, 100, 90, 110, 48]];
  const model = C.makeModel(w.meta, { ...w.files, carbon: file(CARBON, carbon) });
  const st = C.regionStats(model, C.buildDays(model, 30));
  assert.equal(st.regions[0].avg, (48 * 100 + 2 * 300) / 50); // 108, not the plain mean 200
  assert.equal(st.regions[0].min, 90);
  assert.equal(st.regions[0].max, 320);
});

test('wind forecast error is weighted by the number of forecasts', () => {
  const w = lopsided();
  const err = [];
  for (const [k] of C.BUCKETS) err.push(['2026-12-13', k, 48, 100, 10], ['2026-12-14', k, 2, 900, -90]);
  const model = C.makeModel(w.meta, { ...w.files, err: file(ERR, err) });
  const p = C.errStats(model, C.buildDays(model, 30)).per[0];
  assert.equal(p.n, 50);
  assert.equal(p.mae, (48 * 100 + 2 * 900) / 50); // 120, not 500
  assert.equal(p.bias, (48 * 10 + 2 * -90) / 50); // 6, not -40
});

test('the mix: other is what is left after renewables, nuclear and gas; other renewables exclude wind', () => {
  const day = C.buildDays(lopsided().model, 30)[0];
  assert.deepEqual(day.mix, { wind: 10000, renew: 2000, nuclear: 4000, gas: 5000, other: 30000 - 12000 - 4000 - 5000 });
  assert.equal(day.mix.other, 9000);
});

test('daily carbon comes from the half hours, not from the daily summary (which says 999 here)', () => {
  const days = C.buildDays(lopsided().model, 30);
  assert.equal(days[0].carbon, 100);
  assert.equal(days[1].carbon, 300);
  // With no half-hourly file at all, the daily summary is the fallback.
  const w = lopsided();
  const noHalf = C.makeModel(w.meta, { daily: w.files.daily });
  assert.equal(C.buildDays(noHalf, 30)[0].carbon, 999);
});

test('a note that already ends with a full stop does not get a second one', () => {
  const w = world({ first: '2026-12-13', incomplete: [{ date: '2026-12-14', periods_present: 48, periods_expected: 48 }], carbon: d => d === '2026-12-14' ? null : 100 });
  const d = C.buildDays(w.model, 30).find(x => x.date === '2026-12-14');
  assert.ok(!/\.\./.test(C.wcNote(d)), C.wcNote(d));
  assert.match(C.wcNote(d), /day before\. No carbon forecast$/);
});
