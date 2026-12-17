'use strict';
/* The dashboard's calculations and wording, with no access to the page. dashboard.js draws; this file
   decides what the numbers and the sentences are, so that node can test them (tests/js). It exposes
   one global, DashboardCore, and touches no document, no window and no network. */

const DashboardCore = (() => {
  const SCHEMA_VERSION = 1;
  const READINGS_PER_PERIOD = 120; // frequency readings are 15 seconds apart: 120 in a half hour
  const COVERED = 0.99;            // a day with fewer readings than this share of the expected ones is partial

  /* ---------------------------------------------------------------- small helpers */

  const isNumber = v => v != null && Number.isFinite(Number(v));
  const num = (v, d = 0) => isNumber(v)
    ? Number(v).toLocaleString('en-GB', { minimumFractionDigits: d, maximumFractionDigits: d })
    : 'not available';
  const UK_DATE = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/London' });
  const ukDateOf = iso => UK_DATE.format(new Date(iso));
  const DAY_PARTS = new Intl.DateTimeFormat('en-GB', { timeZone: 'UTC', weekday: 'short', day: 'numeric', month: 'short' });
  const dayLabel = (date, long) => {
    const p = Object.fromEntries(DAY_PARTS.formatToParts(new Date(date + 'T12:00:00Z')).map(x => [x.type, x.value]));
    return long ? `${p.weekday} ${p.day} ${p.month}` : `${p.day} ${p.month}`;
  };
  const weekday = date => new Date(date + 'T12:00:00Z').getUTCDay();
  const addDays = (date, n) => new Date(Date.parse(date + 'T12:00:00Z') + n * 864e5).toISOString().slice(0, 10);
  const daysBetween = (from, to) => Math.round((Date.parse(to + 'T12:00:00Z') - Date.parse(from + 'T12:00:00Z')) / 864e5);
  const ukWhen = iso => new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/London', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }).format(new Date(iso));
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
  const rows = f => f.rows.map(r => Object.fromEntries(f.columns.map((c, i) => [c, r[i]])));
  const mean = list => list.length ? list.reduce((a, b) => a + b, 0) / list.length : null;
  const niceScale = (max, maxTicks) => {
    for (const mag of [1, 10, 100, 1000, 10000, 100000]) {
      for (const m of [1, 2, 5]) {
        const step = m * mag;
        if (Math.ceil(max / step) <= maxTicks) return { max: Math.ceil(max / step) * step, step };
      }
    }
    return { max: Math.ceil(max), step: Math.ceil(max / maxTicks) };
  };
  const ticksOf = sc => Array.from({ length: Math.round(sc.max / sc.step) + 1 }, (_, i) => i * sc.step);

  /* ---------------------------------------------------------------- the model */

  /* meta is meta.json; files holds whichever data files loaded: {half, daily, carbon, err, freq}. */
  function makeModel(meta, files) {
    const info = meta.days;
    const daily = new Map(files.daily ? rows(files.daily).map(r => [r.settlement_date, r]) : []);
    const byDay = new Map();
    if (files.half) {
      for (const r of rows(files.half)) {
        let d = byDay.get(r.settlement_date);
        if (!d) byDay.set(r.settlement_date, d = { n: 0, wind: 0, renewable: 0, nuclear: 0, gas: 0, total: 0, demand: 0, nd: 0, carbon: 0, nc: 0 });
        d.n++;
        d.wind += r.wind_mw; d.renewable += r.renewable_mw; d.nuclear += r.nuclear_mw; d.gas += r.gas_mw; d.total += r.total_generation_mw;
        if (r.demand_mw != null) { d.demand += r.demand_mw; d.nd++; }
        if (isNumber(r.gb_carbon_gco2_kwh)) { d.carbon += r.gb_carbon_gco2_kwh; d.nc++; } // only half hours that exist: today counts up to now
      }
    }
    const freqDay = new Map();
    if (files.freq) {
      for (const r of rows(files.freq)) {
        const date = ukDateOf(r.period_start);
        let d = freqDay.get(date);
        if (!d) freqDay.set(date, d = { min: 99, max: 0, secs: 0, readings: 0 });
        d.min = Math.min(d.min, r.min_hz); d.max = Math.max(d.max, r.max_hz);
        d.secs += r.seconds_outside_operational_limits; d.readings += r.readings;
      }
    }
    return {
      today: info.today.date, todayInfo: info.today, first: info.first || null,
      missing: new Set(info.missing), incomplete: new Map(info.incomplete.map(d => [d.date, d])),
      daily, byDay, freqDay, halfLoaded: !!files.half,
      regions: meta.regions,
      carbon: files.carbon ? rows(files.carbon) : [],
      err: files.err ? rows(files.err) : [],
    };
  }

  /* The dates on the axis: the chosen range, but never before the first day that has data.
     Nothing before that is drawn, and nothing before it can be "missing". */
  function axisDates(model, range) {
    const start = addDays(model.today, 1 - range);
    let from = start;
    if (model.first == null) from = model.today;
    else if (model.first > start) from = model.first;
    if (from > model.today) from = model.today;
    return Array.from({ length: daysBetween(from, model.today) + 1 }, (_, i) => addDays(from, i));
  }

  function dayModel(model, date) {
    const has = model.daily.has(date) || model.byDay.has(date);
    const status = date === model.today ? 'today' : model.missing.has(date) ? 'missing'
      : model.incomplete.has(date) ? 'incomplete' : has ? 'ok' : 'missing';
    const m = { date, status, present: null, expected: null };
    if (status === 'missing') return m;
    const ds = model.daily.get(date), h = model.byDay.get(date), f = model.freqDay.get(date);
    if (status === 'today') { m.present = model.todayInfo.periods_present; m.expected = model.todayInfo.periods_expected; }
    else if (status === 'incomplete') { const i = model.incomplete.get(date); m.present = i.periods_present; m.expected = i.periods_expected; }
    if (ds) {
      if (m.present == null) { m.present = ds.periods_present; m.expected = ds.periods_expected; }
      m.windShare = ds.wind_share_pct; m.peak = ds.peak_demand_mw;
    }
    if (h) {
      const avg = k => h[k] / h.n;
      m.mix = { wind: avg('wind'), renew: avg('renewable') - avg('wind'), nuclear: avg('nuclear'), gas: avg('gas'), other: avg('total') - avg('renewable') - avg('nuclear') - avg('gas') };
      m.total = avg('total'); m.demand = h.nd ? h.demand / h.nd : null; m.sumWind = h.wind; m.sumTotal = h.total;
    }
    // GB carbon: the mean of the half hours that exist (so today counts up to now). Only when the
    // half-hourly file did not load at all is the daily summary's figure used instead.
    m.carbonSum = h ? h.carbon : 0; m.carbonN = h ? h.nc : 0;
    m.carbon = m.carbonN ? m.carbonSum / m.carbonN : (!model.halfLoaded && ds && isNumber(ds.avg_gb_carbon_gco2_kwh) ? ds.avg_gb_carbon_gco2_kwh : null);
    if (f) {
      m.freq = f;
      m.freqCoverage = f.readings / ((m.expected || 48) * READINGS_PER_PERIOD);
    }
    m.freqState = !f ? 'none' : status === 'today' ? 'today' : m.freqCoverage < COVERED ? 'partial' : 'full';
    return m;
  }

  const buildDays = (model, range) => axisDates(model, range).map(date => dayModel(model, date));

  /* The same days, with the status that chart 5 should draw: from the frequency readings. */
  const freqDays = days => days.map(d => {
    if (d.status === 'missing' || d.status === 'today') return d;
    return { ...d, status: d.freqState === 'none' ? 'missing' : d.freqState === 'partial' ? 'incomplete' : 'ok' };
  });

  const defaultIndex = days => {
    for (let i = days.length - 1; i >= 0; i--) if (days[i].status === 'ok' || days[i].status === 'incomplete') return i;
    return days.length - 1;
  };

  /* ---------------------------------------------------------------- wording: status of a day */

  const statusText = d => ({
    missing: 'No data for this day.',
    today: d.present === 0 ? 'Today: no data yet.' : `Today so far: ${d.present} of ${d.expected} half hours loaded.`,
    incomplete: d.present === d.expected
      ? `Flagged as incomplete by the data checks: all ${d.present} half hours are there, but fewer fuel types reported than the day before.`
      : `Some data is missing: ${d.present} of ${d.expected} half hours.`,
    ok: '',
  }[d.status]);
  const noteOf = d => statusText(d).replace(/^No data.*/, 'No data');

  /* What each span of days is called, when the data may cover fewer days than the range. */
  function spanIn(days, range) {
    const n = days.length;
    if (n >= range) return `in the last ${range} days`;
    if (n === 1) return days[0].status === 'today' ? 'so far today' : `on ${dayLabel(days[0].date)}`;
    return `in the ${n} days since ${dayLabel(days[0].date)}`;
  }
  function spanFor(days, range) {
    const n = days.length;
    if (n >= range) return `for the last ${range} days`;
    if (n === 1) return `for ${dayLabel(days[0].date)}`;
    return `for the ${n} days since ${dayLabel(days[0].date)}`;
  }

  /* One definition of the GB carbon average: all half hours that exist in the days, weighted by half hour. */
  function gbCarbon(days) {
    let s = 0, n = 0;
    for (const d of days) if (d.carbonN) { s += d.carbonSum; n += d.carbonN; }
    if (n) return s / n;
    return mean(days.filter(d => isNumber(d.carbon)).map(d => d.carbon));
  }

  /* ---------------------------------------------------------------- headline */

  /* Wind share of the days together: all wind energy over all generation (not a mean of daily shares). */
  function windShare(days) {
    const ok = days.filter(d => d.sumTotal);
    if (ok.length) return 100 * ok.reduce((a, d) => a + d.sumWind, 0) / ok.reduce((a, d) => a + d.sumTotal, 0);
    return mean(days.filter(d => d.windShare != null).map(d => d.windShare));
  }

  function headline(days, range, halfFailed) {
    const ok = days.filter(d => d.sumTotal);
    if (!ok.length) {
      return {
        title: halfFailed ? 'Chart data is being updated.' : `No generation data ${spanFor(days, range)}.`,
        detail: halfFailed ? 'Reload in a minute.' : '',
      };
    }
    const share = windShare(days);
    const dem = mean(ok.filter(d => d.demand != null).map(d => d.demand));
    const car = gbCarbon(days);
    const parts = [];
    if (isNumber(dem)) parts.push(`demand averaged ${num(dem)} MW`);
    if (isNumber(car)) parts.push(`carbon intensity averaged ${num(car)} gCO2/kWh (NESO forecast)`);
    const lost = days.filter(d => d.status === 'missing').length;
    return {
      title: `Wind supplied ${num(share, 0)}% of GB's metered generation ${spanIn(days, range)}.`,
      detail: 'Share of transmission-metered generation (most solar not included).'
        + (parts.length ? ` Over the same days, ${parts.join(' and ')}.` : '')
        + (lost ? ` ${plural(lost, 'day with no data is', 'days with no data are')} left out.` : ''),
    };
  }

  /* ---------------------------------------------------------------- chart 1: mix */

  const SERIES = [['wind', 'Wind', 'c-wind'], ['renew', 'Other renewables', 'c-renew'], ['nuclear', 'Nuclear', 'c-nuclear'], ['gas', 'Gas', 'c-gas'], ['other', 'Other', 'c-other']];

  function mixReadout(d) {
    if (!d.mix) return statusText(d);
    const mix = SERIES.map(([k, n]) => `${n.toLowerCase()} ${num(d.mix[k])}`).join(', ');
    return `average metered generation ${num(d.total)} MW (${mix}). Demand averaged ${num(d.demand)} MW${d.peak ? `, peaking at ${num(d.peak)} MW` : ''}. ${statusText(d)}`;
  }
  function altMix(days) {
    const ok = days.filter(d => d.mix);
    const avg = k => ok.reduce((s, d) => s + d.mix[k], 0) / ok.length;
    const gaps = days.filter(d => d.status === 'missing').length;
    return `Stacked columns, one per day, ${dayLabel(days[0].date)} to ${dayLabel(days[days.length - 1].date)}: average metered generation in MW by fuel group, with a line for demand. `
      + `Over these days wind averaged ${num(avg('wind'))} MW, gas ${num(avg('gas'))} MW and nuclear ${num(avg('nuclear'))} MW.`
      + (gaps ? ` ${gaps} day${gaps > 1 ? 's have' : ' has'} no data.` : '') + ' The same numbers are in the table below.';
  }

  /* ---------------------------------------------------------------- chart 2: wind share and carbon */

  const noCarbon = d => d.windShare != null && d.carbon == null;
  function wcReadout(d) {
    if (d.windShare == null) return statusText(d);
    const carbon = d.carbon == null ? 'No carbon forecast for this day.' : `Carbon intensity averaged ${num(d.carbon)} gCO2/kWh (NESO forecast).`;
    return `wind supplied ${num(d.windShare, 1)}% of metered generation. ${carbon} ${statusText(d)}`;
  }
  const wcNote = d => [noteOf(d), noCarbon(d) ? 'No carbon forecast' : ''].filter(Boolean).map(t => t.replace(/\.$/, '')).join('. ');
  function altWindCarbon(days) {
    const ok = days.filter(d => d.windShare != null);
    const wind = windShare(days);
    const hi = ok.reduce((a, d) => d.windShare > a.windShare ? d : a), lo = ok.reduce((a, d) => d.windShare < a.windShare ? d : a);
    const car = gbCarbon(days.filter(d => d.carbon != null));
    return `Two aligned column charts, one column per day, ${dayLabel(days[0].date)} to ${dayLabel(days[days.length - 1].date)}. Top: wind share of metered generation, averaging ${num(wind, 0)}%, from ${num(lo.windShare, 0)}% on ${dayLabel(lo.date)} to ${num(hi.windShare, 0)}% on ${dayLabel(hi.date)}. Bottom: GB carbon intensity (NESO forecast), averaging ${num(car)} gCO2/kWh${days.some(noCarbon) ? ', over the days that have a forecast' : ''}. The same numbers are in the table below.`;
  }

  /* ---------------------------------------------------------------- chart 3: regions */

  /* Regional rows of today are left out: they average the forecast for the whole day, including
     half hours that have not happened. Averages are weighted by half hours. */
  function regionStats(model, days) {
    const dates = new Set(days.filter(d => d.status !== 'today').map(d => d.date));
    const agg = new Map(), used = new Set();
    for (const r of model.carbon) {
      if (!dates.has(r.forecast_date)) continue;
      used.add(r.forecast_date);
      let a = agg.get(r.region_id);
      if (!a) agg.set(r.region_id, a = { id: r.region_id, w: 0, s: 0, min: 1e9, max: 0 });
      a.w += r.half_hours; a.s += r.avg_gco2_kwh * r.half_hours;
      a.min = Math.min(a.min, r.min_gco2_kwh); a.max = Math.max(a.max, r.max_gco2_kwh);
    }
    const info = new Map((model.regions || []).map(r => [r.id, r]));
    const list = [...agg.values()].filter(a => info.has(a.id) && a.w > 0)
      .map(a => ({ ...a, avg: a.s / a.w, name: info.get(a.id).name, aggregate: info.get(a.id).is_aggregate }));
    const regions = list.filter(r => !r.aggregate).sort((a, b) => a.avg - b.avg);
    const nations = [18, 16, 15, 17].map(id => list.find(r => r.id === id)).filter(Boolean);
    const sorted = [...used].sort();
    return {
      regions, nations, all: [...regions, ...nations], gb: list.find(r => r.id === 18) || null,
      nd: sorted.length, from: sorted[0], to: sorted[sorted.length - 1],
    };
  }
  function regionReadout(r, st) {
    const gb = st.gb && r.id !== 18 ? `GB averaged ${num(st.gb.avg)}. ` : '';
    const span = st.nd === 1 ? `On ${dayLabel(st.from)} (today is left out).`
      : `Over ${st.nd} finished days, ${dayLabel(st.from)} to ${dayLabel(st.to)}.`;
    return `average ${num(r.avg)} gCO2/kWh (NESO forecast). Lowest half hour ${num(r.min)}, highest ${num(r.max)}. ${gb}${span}`;
  }
  function altRegions(st) {
    const first = st.regions[0], last = st.regions[st.regions.length - 1];
    return `Ranked dot plot of carbon intensity by region, ${plural(st.nd, 'finished day', 'finished days')}, from cleanest to most carbon-heavy. Cleanest: ${first.name} at ${num(first.avg)} gCO2/kWh. Highest: ${last.name} at ${num(last.avg)}. GB averaged ${st.gb ? num(st.gb.avg) : 'not available'}. All values are NESO forecasts. The same numbers are in the table below.`;
  }

  /* ---------------------------------------------------------------- chart 4: wind forecast error */

  const BUCKETS = [['0-6h', '0 to 6 hours ahead'], ['6-12h', '6 to 12 hours ahead'], ['12-24h', '12 to 24 hours ahead'], ['24h+', 'More than 24 hours ahead']];
  function errStats(model, days) {
    const from = days[0].date, to = days[days.length - 1].date;
    const dates = new Set();
    const per = BUCKETS.map(([key, name]) => {
      const r = model.err.filter(x => x.horizon_bucket === key && x.forecast_for_date >= from && x.forecast_for_date <= to);
      r.forEach(x => dates.add(x.forecast_for_date));
      const n = r.reduce((s, x) => s + x.forecasts, 0);
      return { key, name, days: r, n, mae: r.reduce((s, x) => s + x.mae_mw * x.forecasts, 0) / n, bias: r.reduce((s, x) => s + x.bias_mw * x.forecasts, 0) / n };
    });
    return { per, nd: dates.size };
  }
  function errReadout(p) {
    const worst = p.days.reduce((a, x) => x.mae_mw > a.mae_mw ? x : a);
    return `forecasts were off by ${num(p.mae)} MW on average (mean absolute error, ${num(p.n)} hourly forecasts over ${plural(p.days.length, 'day', 'days')}). They ran ${num(Math.abs(p.bias))} MW too ${p.bias >= 0 ? 'high' : 'low'} on average. The worst day was ${dayLabel(worst.forecast_for_date, true)} at ${num(worst.mae_mw)} MW.`;
  }
  function altErr(st) {
    const { per, nd } = st;
    return `Bars and dots for four forecast horizons over ${plural(nd, 'day', 'days')}. Bars show the average error in MW; each dot is one day. Errors range from ${num(per[0].mae)} MW for forecasts made up to 6 hours ahead to ${num(per[3].mae)} MW for forecasts made more than 24 hours ahead. The same numbers are in the table below.`;
  }

  /* ---------------------------------------------------------------- chart 5: frequency */

  const pct = d => Math.min(99, Math.round(d.freqCoverage * 100));
  function freqReadout(d) {
    if (!d.freq) {
      return d.status === 'missing' ? 'No data for this day.'
        : d.status === 'today' ? 'No frequency readings yet today.' : 'No frequency data for this day.';
    }
    const s = d.freq.secs, t = s >= 120 ? `${num(s / 60, 1)} minutes` : `${s} seconds`;
    const lowHigh = `Lowest ${num(d.freq.min, 2)} Hz, highest ${num(d.freq.max, 2)} Hz.`;
    if (d.freqState === 'today') {
      return `${s ? `outside 49.8 to 50.2 Hz for about ${t} so far today (from 15-second readings)` : 'no readings outside 49.8 to 50.2 Hz so far today'}. ${lowHigh} ${statusText(d)}`;
    }
    if (d.freqState === 'partial') {
      const cover = `readings cover ${pct(d)}% of the day`;
      return `${s ? `outside 49.8 to 50.2 Hz for about ${t} (from 15-second readings; ${cover})` : `no readings outside 49.8 to 50.2 Hz; ${cover}`}. ${lowHigh}`;
    }
    return `${s ? `outside 49.8 to 50.2 Hz for about ${t} (from 15-second readings)` : 'inside 49.8 to 50.2 Hz all day'}. ${lowHigh}`;
  }
  const freqNote = d => d.status === 'missing' ? 'No data' : d.freqState === 'none' ? (d.status === 'today' ? 'No readings yet' : 'No data')
    : d.freqState === 'partial' ? `Readings cover ${pct(d)}% of the day` : d.freqState === 'today' ? 'Today so far' : '';
  function altFreq(days) {
    const ok = days.filter(d => d.freq);
    const worst = ok.reduce((a, d) => d.freq.secs > a.freq.secs ? d : a);
    const thin = days.filter(d => d.status !== 'today' && (d.freqState === 'partial' || d.freqState === 'none')).length;
    return `Column chart, one column per day, ${dayLabel(days[0].date)} to ${dayLabel(days[days.length - 1].date)}: about how many seconds each day grid frequency was outside 49.8 to 50.2 Hz, counted from readings 15 seconds apart. The most was about ${worst.freq.secs} seconds on ${dayLabel(worst.date)}; the lowest frequency on any day was ${num(Math.min(...ok.map(d => d.freq.min)), 2)} Hz.${thin ? ` ${plural(thin, 'day has', 'days have')} partial or no frequency readings.` : ''} The same numbers are in the table below.`;
  }

  /* ---------------------------------------------------------------- key and credits */

  function keyItems(days, fdays) {
    const all = days.concat(fdays || []);
    const t = days.find(d => d.status === 'today');
    const items = [];
    if (all.some(d => d.status === 'missing')) items.push(['missing', 'No data for the day']);
    if (all.some(d => d.status === 'incomplete')) items.push(['incomplete', 'Some data missing for the day']);
    if (t) items.push(['today', t.present === 0 ? 'Today: no data yet' : `Today so far (${t.present} of ${t.expected} half hours)`]);
    return items;
  }

  const NOT_ENDORSED = 'This is an independent project, not endorsed by Elexon or NESO.';
  /* The credit lines: from meta.json, else from status.json, else the one line that is always true. */
  function credits(meta, status, files, full) {
    let list = meta && Array.isArray(meta.attribution) ? [...meta.attribution] : (status && status.attribution) || [];
    if (full) list = list.concat(...Object.keys(files).map(k => files[k].attribution || []));
    if (!list.length) list = [{ text: NOT_ENDORSED }];
    const seen = new Set();
    return list.filter(a => !seen.has(a.text) && seen.add(a.text));
  }

  return {
    SCHEMA_VERSION, SERIES, BUCKETS, NOT_ENDORSED,
    num, dayLabel, weekday, addDays, ukDateOf, ukWhen, rows, niceScale, ticksOf, daysBetween,
    makeModel, axisDates, dayModel, buildDays, freqDays, defaultIndex, statusText, noteOf,
    spanIn, spanFor, gbCarbon, windShare, headline,
    mixReadout, altMix, wcReadout, wcNote, noCarbon, altWindCarbon,
    regionStats, regionReadout, altRegions, errStats, errReadout, altErr,
    freqReadout, freqNote, altFreq, keyItems, credits,
  };
})();
