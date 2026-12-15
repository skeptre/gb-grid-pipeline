'use strict';
/* The dashboard page: five charts drawn as SVG from the files in data/ (written by `gridpipe status`).
   Text goes in with textContent only, styles come from dashboard.css, and the page asks this site
   for nothing but status.json and data/<file>.json. */

const SVGNS = 'http://www.w3.org/2000/svg';
const STALE_HOURS = 2;
const RETRY_AFTER_MS = 1500;
const FILES = {
  half: 'halfhourly_90d.json',
  daily: 'daily_summary.json',
  carbon: 'carbon_regional_daily.json',
  err: 'wind_forecast_error_daily.json',
  freq: 'frequency_halfhourly_90d.json',
};
const EXPORT_ERRORS = {
  database: 'the database could not be read',
  timeout: 'the database took too long to answer',
  io: 'the data files could not be written',
  other: 'something unexpected went wrong',
};
const NOT_ENDORSED = 'This is an independent project, not endorsed by Elexon or NESO.';

const $ = id => document.getElementById(id);
const el = (tag, attrs = {}, text) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text != null) n.textContent = text;
  return n;
};
const S = (tag, attrs = {}, parent, text) => {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text != null) n.textContent = text;
  if (parent) parent.append(n);
  return n;
};
const num = (v, d = 0) => v == null ? 'not available'
  : Number(v).toLocaleString('en-GB', { minimumFractionDigits: d, maximumFractionDigits: d });
const UK_DATE = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/London' });
const ukDateOf = iso => UK_DATE.format(new Date(iso));
const DAY_PARTS = new Intl.DateTimeFormat('en-GB', { timeZone: 'UTC', weekday: 'short', day: 'numeric', month: 'short' });
const dayLabel = (date, long) => {
  const p = Object.fromEntries(DAY_PARTS.formatToParts(new Date(date + 'T12:00:00Z')).map(x => [x.type, x.value]));
  return long ? `${p.weekday} ${p.day} ${p.month}` : `${p.day} ${p.month}`;
};
const weekday = date => new Date(date + 'T12:00:00Z').getUTCDay();
const addDays = (date, n) => new Date(Date.parse(date + 'T12:00:00Z') + n * 864e5).toISOString().slice(0, 10);
const ukWhen = iso => new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/London', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }).format(new Date(iso));
const rows = f => f.rows.map(r => Object.fromEntries(f.columns.map((c, i) => [c, r[i]])));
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

/* ------------------------------------------------------------------ loading */

/* The only way this page asks for anything. The name must be status.json or a file in data/. */
const ALLOWED_PATH = /^(status\.json|data\/[a-z0-9_]+\.json)$/;
async function getJson(path, { version, fresh } = {}) {
  if (!ALLOWED_PATH.test(path)) throw new Error('not a file of this site');
  const url = version ? `${path}?v=${encodeURIComponent(version)}` : path;
  const response = await fetch(url, fresh ? { cache: 'no-store' } : undefined);
  if (!response.ok) throw new Error(`${path} returned HTTP ${response.status}`);
  return response.json();
}

/* One data file, with `?v=<generated_at of meta.json>`. If it is not there or from another
   moment (a deploy is in progress), try once more, then give up (null). */
async function getDataFile(name, generatedAt) {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const file = await getJson(`data/${name}`, { version: generatedAt, fresh: attempt > 0 });
      if (file.generated_at === generatedAt) return file;
    } catch (error) { /* try again, then report it as "being updated" */ }
    if (attempt === 0) await new Promise(resolve => setTimeout(resolve, RETRY_AFTER_MS));
  }
  return null;
}

/* ------------------------------------------------------------------ the data model */

const M = { meta: null, status: null, files: {}, failed: new Set(), range: 30 };
let model = null; // built from M by buildModel()

function buildModel() {
  const meta = M.meta;
  const missing = new Set(meta.days.missing);
  const incomplete = new Map(meta.days.incomplete.map(d => [d.date, d]));
  const daily = new Map(M.files.daily ? rows(M.files.daily).map(r => [r.settlement_date, r]) : []);
  const byDay = new Map();
  if (M.files.half) {
    for (const r of rows(M.files.half)) {
      let d = byDay.get(r.settlement_date);
      if (!d) byDay.set(r.settlement_date, d = { n: 0, wind: 0, renewable: 0, nuclear: 0, gas: 0, total: 0, demand: 0, nd: 0 });
      d.n++;
      d.wind += r.wind_mw; d.renewable += r.renewable_mw; d.nuclear += r.nuclear_mw; d.gas += r.gas_mw; d.total += r.total_generation_mw;
      if (r.demand_mw != null) { d.demand += r.demand_mw; d.nd++; }
    }
  }
  const freqDay = new Map();
  if (M.files.freq) {
    for (const r of rows(M.files.freq)) {
      const date = ukDateOf(r.period_start);
      let d = freqDay.get(date);
      if (!d) freqDay.set(date, d = { min: 99, max: 0, secs: 0 });
      d.min = Math.min(d.min, r.min_hz); d.max = Math.max(d.max, r.max_hz); d.secs += r.seconds_outside_operational_limits;
    }
  }
  model = {
    today: meta.days.today.date, missing, incomplete, daily, byDay, freqDay,
    carbon: M.files.carbon ? rows(M.files.carbon) : [],
    err: M.files.err ? rows(M.files.err) : [],
  };
}

function dayModel(date) {
  const t = model.today;
  const has = model.daily.has(date) || model.byDay.has(date);
  const status = date === t ? 'today' : model.missing.has(date) ? 'missing'
    : model.incomplete.has(date) ? 'incomplete' : has ? 'ok' : 'missing';
  const m = { date, status, present: null, expected: null };
  if (status === 'missing') return m;
  const ds = model.daily.get(date), h = model.byDay.get(date), f = model.freqDay.get(date);
  if (status === 'today') { m.present = M.meta.days.today.periods_present; m.expected = M.meta.days.today.periods_expected; }
  else if (status === 'incomplete') { const i = model.incomplete.get(date); m.present = i.periods_present; m.expected = i.periods_expected; }
  if (ds) {
    if (m.present == null) { m.present = ds.periods_present; m.expected = ds.periods_expected; }
    m.windShare = ds.wind_share_pct; m.carbon = ds.avg_gb_carbon_gco2_kwh; m.peak = ds.peak_demand_mw;
  }
  if (h) {
    const avg = k => h[k] / h.n;
    m.mix = { wind: avg('wind'), renew: avg('renewable') - avg('wind'), nuclear: avg('nuclear'), gas: avg('gas'), other: avg('total') - avg('renewable') - avg('nuclear') - avg('gas') };
    m.total = avg('total'); m.demand = h.nd ? h.demand / h.nd : null; m.sumWind = h.wind; m.sumTotal = h.total;
  }
  if (f) m.freq = f;
  return m;
}
const rangeDates = n => Array.from({ length: n }, (_, i) => addDays(model.today, i - n + 1));
const defaultIndex = days => {
  for (let i = days.length - 1; i >= 0; i--) if (days[i].status === 'ok' || days[i].status === 'incomplete') return i;
  return days.length - 1;
};
const statusText = d => ({
  missing: 'No data for this day.',
  today: `Today so far: ${d.present} of ${d.expected} half hours loaded.`,
  incomplete: d.present === d.expected
    ? `Flagged as incomplete by the data checks: all ${d.present} half hours are there, but fewer fuel types reported than the day before.`
    : `Some data is missing: ${d.present} of ${d.expected} half hours.`,
  ok: '',
}[d.status]);
const noteOf = d => statusText(d).replace(/^No data.*/, 'No data');

/* ------------------------------------------------------------------ drawing helpers */

let uid = 0;
const SERIES = [['wind', 'Wind', 'c-wind'], ['renew', 'Other renewables', 'c-renew'], ['nuclear', 'Nuclear', 'c-nuclear'], ['gas', 'Gas', 'c-gas'], ['other', 'Other', 'c-other']];

/* A time panel: one slot per day. Gaps are drawn here, the same way in every chart. */
function timePanel(host, days, o) {
  const W = Math.max(280, Math.floor(host.clientWidth));
  const id = 'h' + (++uid);
  const m = { l: W < 560 ? 46 : 54, r: 4, t: 8, b: o.axis ? 28 : 12 };
  const pw = W - m.l - m.r, ph = o.h - m.t - m.b, N = days.length, slot = pw / N;
  const gap = slot > 24 ? slot * 0.28 : slot > 8 ? 2 : 1, bw = slot - gap;
  const svg = S('svg', { width: W, height: o.h, viewBox: `0 0 ${W} ${o.h}`, 'aria-hidden': 'true', focusable: 'false' });
  const defs = S('defs', {}, svg);
  const pat = S('pattern', { id, width: 5, height: 5, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)' }, defs);
  S('line', { x1: 0, y1: 0, x2: 0, y2: 5, class: 'hatch-line' }, pat);
  const y = v => m.t + ph * (1 - v / o.max);
  const x0 = i => m.l + i * slot + gap / 2, xc = i => m.l + (i + 0.5) * slot, base = m.t + ph;
  for (const t of o.ticks) {
    S('line', { x1: m.l, x2: W - m.r, y1: y(t), y2: y(t), class: 'grid' }, svg);
    S('text', { x: m.l - 6, y: y(t) + 4, class: 'tick end' }, svg, o.fmtTick(t));
  }
  const geom = { y, x0, xc, bw, base, slot, m, pw, ph };
  days.forEach((d, i) => {
    if (d.status === 'missing') {
      S('rect', { x: m.l + i * slot, y: m.t, width: slot, height: ph, class: 'gap-band' }, svg);
      S('rect', { x: x0(i) + 0.5, y: base - 13, width: Math.max(2, bw - 1), height: 12, class: 'gap-stub' }, svg);
      return;
    }
    const span = o.draw(svg, d, i, geom); // {top, bottom} of the mark, or null when this day has no value here
    if (!span) return;
    if (d.status === 'incomplete') {
      S('rect', { x: x0(i), y: span.top, width: bw, height: Math.max(1, span.bottom - span.top), fill: `url(#${id})` }, svg);
      S('path', { d: `M${xc(i)} ${base + 5} l3.5 3.5 l-3.5 3.5 l-3.5 -3.5 z`, class: 'mark-incomplete' }, svg);
    }
    if (d.status === 'today') S('rect', { x: x0(i) - 1.5, y: span.top - 1.5, width: bw + 3, height: span.bottom - span.top + 1.5, class: 'today-edge' }, svg);
  });
  if (o.after) o.after(svg, geom);
  S('line', { x1: m.l, x2: W - m.r, y1: base, y2: base, class: 'base' }, svg);
  if (o.axis) {
    let lastX = -99;
    days.forEach((d, i) => {
      const show = N <= 7 ? true : N <= 30 ? weekday(d.date) === 1 : d.date.endsWith('-01') || i === 0;
      if (!show || i === N - 1) return;
      if (xc(i) - lastX < 44 || W - m.r - xc(i) < 44) return;
      S('text', { x: xc(i), y: o.h - 6, class: 'tick mid' }, svg, N <= 7 ? dayLabel(d.date, true) : dayLabel(d.date));
      lastX = xc(i);
    });
    S('text', { x: Math.min(xc(N - 1), W - m.r - 14), y: o.h - 6, class: 'tick mid strong' }, svg, 'today');
  }
  const guide = S('rect', { class: 'guide', x: 0, y: m.t, width: slot, height: ph, visibility: 'hidden' }, svg);
  host.replaceChildren(svg);
  return {
    svg, geom, N,
    setGuide(i) {
      if (i == null) guide.setAttribute('visibility', 'hidden');
      else { guide.setAttribute('x', m.l + i * slot); guide.setAttribute('visibility', 'visible'); }
    },
    indexAt(clientX) { const r = svg.getBoundingClientRect(); return Math.max(0, Math.min(N - 1, Math.floor((clientX - r.left - m.l) / slot))); },
  };
}

/* One way to wire hover, touch and keyboard to a chart. onMove(null) means "back to the default". */
function wire(host, count, getDefault, onMove, indexAt) {
  let cur = null;
  const set = (i, byKey) => { cur = i; onMove(i, byKey); };
  host.onpointermove = e => set(indexAt(e), false);
  host.onpointerdown = e => set(indexAt(e), false);
  host.onpointerleave = e => { if (e.pointerType !== 'touch') { cur = null; onMove(null); } };
  host.onblur = () => { cur = null; onMove(null); };
  host.onkeydown = e => {
    const k = e.key;
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(k)) return;
    e.preventDefault();
    let i = cur == null ? getDefault() : cur;
    if (k === 'ArrowLeft' || k === 'ArrowUp') i--;
    else if (k === 'ArrowRight' || k === 'ArrowDown') i++;
    else if (k === 'Home') i = 0;
    else i = count - 1;
    set(Math.max(0, Math.min(count - 1, i)), true);
  };
}
function readoutFn(node) {
  return (lead, rest, byKey) => {
    node.setAttribute('aria-live', byKey ? 'polite' : 'off');
    node.replaceChildren(el('strong', {}, lead), rest);
  };
}
function tableFor(host, cols, data) {
  const t = el('table');
  const head = el('tr');
  cols.forEach(([h, isNum]) => head.append(el('th', { scope: 'col', class: isNum ? 'num' : '' }, h)));
  const thead = el('thead');
  thead.append(head);
  t.append(thead);
  const b = el('tbody');
  data.forEach(r => {
    const tr = el('tr');
    r.forEach((c, i) => tr.append(el('td', { class: (cols[i][1] ? 'num' : '') + (cols[i][2] ? ' flag' : '') }, c)));
    b.append(tr);
  });
  t.append(b);
  host.replaceChildren(t);
}

/* A section shows its chart, or a dashed box saying why there is none (text), never both. */
function showChart(prefix, text) {
  $(prefix + '-empty').hidden = text == null;
  if (text != null) $(prefix + '-empty').textContent = text;
  $(prefix + '-plot').hidden = text != null;
  $(prefix + '-details').hidden = text != null;
  if (text != null) $(prefix + '-readout').replaceChildren();
}
const UPDATING = 'Data is being updated. Reload in a minute.';
const noData = thing => `No ${thing} data for these days yet.`;

/* ------------------------------------------------------------------ chart 1: generation mix and demand */

function drawMix(days) {
  if (M.failed.has('half')) return showChart('mix', UPDATING);
  if (!days.some(d => d.mix)) return showChart('mix', noData('generation'));
  showChart('mix', null);
  const host = $('mix-plot'), ro = readoutFn($('mix-readout'));
  const H = innerWidth < 640 ? 200 : 264;
  const top = Math.max(...days.map(d => Math.max(d.total || 0, d.demand || 0)));
  const sc = niceScale(top, 4);
  const fill = (d, byKey) => {
    const lead = `${dayLabel(d.date, true)}: `;
    if (!d.mix) return ro(lead, statusText(d), byKey);
    const mix = SERIES.map(([k, n]) => `${n.toLowerCase()} ${num(d.mix[k])}`).join(', ');
    ro(lead, `average metered generation ${num(d.total)} MW (${mix}). Demand averaged ${num(d.demand)} MW${d.peak ? `, peaking at ${num(d.peak)} MW` : ''}. ${statusText(d)}`, byKey);
  };
  const show = (i, byKey) => { panel.setGuide(i); fill(days[i == null ? defaultIndex(days) : i], byKey); };
  const panel = timePanel(host, days, {
    h: H, max: sc.max, ticks: ticksOf(sc), fmtTick: v => num(v), axis: true,
    draw(svg, d, i, g) {
      if (!d.mix) return null;
      let acc = 0;
      for (const [k, , cls] of SERIES) {
        const v = d.mix[k];
        S('rect', { x: g.x0(i), width: g.bw, y: g.y(acc + v), height: Math.max(0, g.y(acc) - g.y(acc + v)), class: cls + ' seg' }, svg);
        acc += v;
      }
      return { top: g.y(acc), bottom: g.base };
    },
    after(svg, g) { // the demand line breaks wherever a day has no data
      let seg = [];
      const flush = () => {
        if (!seg.length) return;
        const path = seg.map((p, k) => (k ? 'L' : 'M') + p[0] + ' ' + p[1]).join(' ');
        S('path', { d: path, class: 'demand-case' }, svg);
        S('path', { d: path, class: 'demand' }, svg);
        if (seg.length === 1) S('circle', { cx: seg[0][0], cy: seg[0][1], r: 2.5, class: 'demand-dot' }, svg);
        seg = [];
      };
      days.forEach((d, i) => { if (d.demand == null) flush(); else seg.push([g.xc(i), g.y(d.demand)]); });
      flush();
      days.forEach((d, i) => {
        if (d.demand != null && (d.status === 'incomplete' || d.status === 'today')) S('circle', { cx: g.xc(i), cy: g.y(d.demand), r: 3.2, class: 'demand-dot' }, svg);
      });
    },
  });
  wire(host, days.length, () => defaultIndex(days), show, e => panel.indexAt(e.clientX));
  show(null);
  host.setAttribute('aria-label', altMix(days));
  tableFor($('mix-table'), [['Day'], ['Wind, MW', 1], ['Other renewables, MW', 1], ['Nuclear, MW', 1], ['Gas, MW', 1], ['Other, MW', 1], ['Demand, MW', 1], ['Note', 0, 1]],
    days.slice().reverse().map(d => [dayLabel(d.date, true), ...(d.mix ? SERIES.map(([k]) => num(d.mix[k])) : ['', '', '', '', '']), d.demand != null ? num(d.demand) : '', noteOf(d)]));
}
function altMix(days) {
  const ok = days.filter(d => d.mix);
  const avg = k => ok.reduce((s, d) => s + d.mix[k], 0) / ok.length;
  const gaps = days.filter(d => d.status === 'missing').length;
  return `Stacked columns, one per day, ${dayLabel(days[0].date)} to ${dayLabel(days[days.length - 1].date)}: average metered generation in MW by fuel group, with a line for demand. `
    + `Over these days wind averaged ${num(avg('wind'))} MW, gas ${num(avg('gas'))} MW and nuclear ${num(avg('nuclear'))} MW.`
    + (gaps ? ` ${gaps} day${gaps > 1 ? 's have' : ' has'} no data.` : '') + ' The same numbers are in the table below.';
}

/* ------------------------------------------------------------------ chart 2: wind share above carbon, one time axis */

function drawWindCarbon(days) {
  if (M.failed.has('daily')) return showChart('wc', UPDATING);
  if (!days.some(d => d.windShare != null)) return showChart('wc', noData('wind or carbon'));
  showChart('wc', null);
  const box = $('wc-plot'), ro = readoutFn($('wc-readout'));
  const small = innerWidth < 640, HP = small ? 110 : 128;
  const cmax = niceScale(Math.max(...days.map(d => d.carbon || 0)), 4);
  const fill = (i, byKey) => {
    const d = days[i], lead = `${dayLabel(d.date, true)}: `;
    if (d.windShare == null) return ro(lead, statusText(d), byKey);
    ro(lead, `wind supplied ${num(d.windShare, 1)}% of metered generation. Carbon intensity averaged ${num(d.carbon)} gCO2/kWh (NESO forecast). ${statusText(d)}`, byKey);
  };
  const guides = [];
  const sync = (i, byKey) => { guides.forEach(p => p.setGuide(i)); fill(i == null ? defaultIndex(days) : i, byKey); };
  const pw = timePanel($('wind-plot'), days, {
    h: HP, max: 100, ticks: [0, 50, 100], fmtTick: v => v + '%', axis: false,
    draw(svg, d, i, g) {
      if (d.windShare == null) return null;
      S('rect', { x: g.x0(i), width: g.bw, y: g.y(d.windShare), height: g.base - g.y(d.windShare), class: 'c-wind' }, svg);
      return { top: g.y(d.windShare), bottom: g.base };
    },
  });
  const pc = timePanel($('carbon-plot'), days, {
    h: HP + 26, max: cmax.max, ticks: ticksOf(cmax), fmtTick: v => num(v), axis: true,
    draw(svg, d, i, g) {
      if (d.carbon == null) return null;
      S('rect', { x: g.x0(i), width: g.bw, y: g.y(d.carbon), height: g.base - g.y(d.carbon), class: 'c-carbon' }, svg);
      return { top: g.y(d.carbon), bottom: g.base };
    },
  });
  guides.push(pw, pc);
  wire(box, days.length, () => defaultIndex(days), sync, e => pw.indexAt(e.clientX));
  sync(null);
  const ok = days.filter(d => d.windShare != null);
  const mean = k => ok.reduce((s, d) => s + d[k], 0) / ok.length;
  const hi = ok.reduce((a, d) => d.windShare > a.windShare ? d : a), lo = ok.reduce((a, d) => d.windShare < a.windShare ? d : a);
  box.setAttribute('aria-label', `Two aligned column charts, one column per day, ${dayLabel(days[0].date)} to ${dayLabel(days[days.length - 1].date)}. Top: wind share of metered generation, averaging ${num(mean('windShare'), 0)}%, from ${num(lo.windShare, 0)}% on ${dayLabel(lo.date)} to ${num(hi.windShare, 0)}% on ${dayLabel(hi.date)}. Bottom: GB carbon intensity (NESO forecast), averaging ${num(mean('carbon'))} gCO2/kWh. The same numbers are in the table below.`);
  tableFor($('wc-table'), [['Day'], ['Wind share, %', 1], ['Carbon, gCO2/kWh', 1], ['Note', 0, 1]],
    days.slice().reverse().map(d => [dayLabel(d.date, true), d.windShare != null ? num(d.windShare, 1) : '', d.carbon != null ? num(d.carbon) : '', noteOf(d)]));
}

/* ------------------------------------------------------------------ chart 3: carbon by region */

function drawRegions(days) {
  if (M.failed.has('carbon')) return showChart('region', UPDATING);
  const from = days[0].date, to = days[days.length - 1].date;
  const agg = new Map();
  for (const r of model.carbon) {
    if (r.forecast_date < from || r.forecast_date > to) continue; // forecast days after today are not shown
    let a = agg.get(r.region_id);
    if (!a) agg.set(r.region_id, a = { id: r.region_id, w: 0, s: 0, min: 1e9, max: 0 });
    a.w += r.half_hours; a.s += r.avg_gco2_kwh * r.half_hours;
    a.min = Math.min(a.min, r.min_gco2_kwh); a.max = Math.max(a.max, r.max_gco2_kwh);
  }
  const info = new Map(M.meta.regions.map(r => [r.id, r]));
  const list = [...agg.values()].filter(a => info.has(a.id)).map(a => ({ ...a, avg: a.s / a.w, name: info.get(a.id).name, aggregate: info.get(a.id).is_aggregate }));
  if (!list.length) return showChart('region', noData('regional carbon'));
  showChart('region', null);
  const host = $('region-plot'), ro = readoutFn($('region-readout'));
  const W0 = Math.floor(host.clientWidth), narrow = W0 < 560;
  const regions = list.filter(r => !r.aggregate).sort((a, b) => a.avg - b.avg);
  const nations = [18, 16, 15, 17].map(id => list.find(r => r.id === id)).filter(Boolean);
  const gb = list.find(r => r.id === 18);
  const all = [...regions, ...nations];
  const sc = niceScale(Math.max(...all.map(r => r.max)), 5);
  const W = Math.max(280, W0), labelW = narrow ? 0 : 184, rowH = narrow ? 44 : 30, right = 40, top = 22, headH = 26;
  const px0 = labelW + 6 + (narrow ? 4 : 0), px1 = W - right, X = v => px0 + (px1 - px0) * v / sc.max;
  const yRow = i => top + (i < regions.length ? i * rowH : regions.length * rowH + headH + (i - regions.length) * rowH);
  const H = yRow(all.length - 1) + rowH + 26;
  const svg = S('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true', focusable: 'false' });
  for (const v of ticksOf(sc)) {
    S('line', { x1: X(v), x2: X(v), y1: top - 6, y2: H - 22, class: 'grid' }, svg);
    S('text', { x: X(v), y: H - 6, class: 'tick mid' }, svg, num(v));
  }
  S('text', { x: 0, y: top + regions.length * rowH + 16, class: 'group-label' }, svg, 'GB and its nations');
  const sel = S('rect', { class: 'rowsel', x: 0, width: W, height: rowH, visibility: 'hidden' }, svg);
  all.forEach((r, i) => {
    const yy = yRow(i), cy = yy + (narrow ? 28 : rowH / 2 - 1);
    S('text', { x: 0, y: narrow ? yy + 14 : cy + 5, class: 'rowlabel' }, svg, r.name);
    S('line', { x1: X(r.min), x2: X(r.max), y1: cy, y2: cy, class: 'whisker' }, svg);
    S('line', { x1: X(r.min), x2: X(r.min), y1: cy - 4, y2: cy + 4, class: 'whisker' }, svg);
    S('line', { x1: X(r.max), x2: X(r.max), y1: cy - 4, y2: cy + 4, class: 'whisker' }, svg);
    S('circle', { cx: X(r.avg), cy, r: 6, class: (r.aggregate ? 'c-ink' : 'c-carbon') + ' pt' }, svg);
    S('text', { x: px1 + 4, y: cy + 4.5, class: 'value' }, svg, num(r.avg));
  });
  if (gb) S('line', { x1: X(gb.avg), x2: X(gb.avg), y1: top - 6, y2: H - 22, class: 'ref' }, svg);
  host.replaceChildren(svg);
  const fill = (i, byKey) => {
    if (i == null) { sel.setAttribute('visibility', 'hidden'); i = 0; }
    else { sel.setAttribute('y', yRow(i) - (narrow ? 2 : 4)); sel.setAttribute('visibility', 'visible'); }
    const r = all[i];
    ro(`${r.name}: `, `average ${num(r.avg)} gCO2/kWh (NESO forecast). Lowest half hour ${num(r.min)}, highest ${num(r.max)}. ${gb && r.id !== 18 ? `GB averaged ${num(gb.avg)}. ` : ''}Over ${days.length} days, ${dayLabel(from)} to ${dayLabel(to)}.`, byKey);
  };
  const idxAt = e => {
    const r = svg.getBoundingClientRect(), yy = e.clientY - r.top;
    let best = 0;
    all.forEach((_, i) => { if (yy >= yRow(i) - 4) best = i; });
    return best;
  };
  wire(host, all.length, () => 0, fill, idxAt);
  fill(null);
  host.setAttribute('aria-label', `Ranked dot plot of carbon intensity by region, ${days.length} days, from cleanest to most carbon-heavy. Cleanest: ${regions[0].name} at ${num(regions[0].avg)} gCO2/kWh. Highest: ${regions[regions.length - 1].name} at ${num(regions[regions.length - 1].avg)}. GB averaged ${gb ? num(gb.avg) : 'not available'}. All values are NESO forecasts. The same numbers are in the table below.`);
  tableFor($('region-table'), [['Region'], ['Average, gCO2/kWh', 1], ['Lowest half hour', 1], ['Highest half hour', 1]], all.map(r => [r.name, num(r.avg), num(r.min), num(r.max)]));
}

/* ------------------------------------------------------------------ chart 4: wind forecast error */

const BUCKETS = [['0-6h', '0 to 6 hours ahead'], ['6-12h', '6 to 12 hours ahead'], ['12-24h', '12 to 24 hours ahead'], ['24h+', 'More than 24 hours ahead']];
function drawErr(days) {
  if (M.failed.has('err')) return showChart('err', UPDATING);
  const from = days[0].date, to = days[days.length - 1].date;
  const per = BUCKETS.map(([key, name]) => {
    const r = model.err.filter(x => x.horizon_bucket === key && x.forecast_for_date >= from && x.forecast_for_date <= to);
    const n = r.reduce((s, x) => s + x.forecasts, 0);
    return { key, name, days: r, n, mae: r.reduce((s, x) => s + x.mae_mw * x.forecasts, 0) / n, bias: r.reduce((s, x) => s + x.bias_mw * x.forecasts, 0) / n };
  });
  if (per.some(p => !p.n)) return showChart('err', noData('forecast'));
  showChart('err', null);
  const host = $('err-plot'), ro = readoutFn($('err-readout'));
  const W0 = Math.floor(host.clientWidth), narrow = W0 < 560;
  const sc = niceScale(Math.max(...per.flatMap(p => p.days.map(x => x.mae_mw))), 4);
  const W = Math.max(280, W0), labelW = narrow ? 0 : 184, rowH = narrow ? 74 : 62, right = 8, top = 8, px0 = labelW + 6, px1 = W - right, X = v => px0 + (px1 - px0) * v / sc.max;
  const H = top + per.length * rowH + 26;
  const svg = S('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true', focusable: 'false' });
  for (const v of ticksOf(sc)) {
    S('line', { x1: X(v), x2: X(v), y1: top, y2: H - 22, class: 'grid' }, svg);
    S('text', { x: X(v), y: H - 6, class: 'tick ' + (v === sc.max ? 'end' : 'mid') }, svg, num(v));
  }
  const sel = S('rect', { class: 'rowsel', x: 0, width: W, height: rowH - 6, visibility: 'hidden' }, svg);
  per.forEach((p, i) => {
    const yy = top + i * rowH;
    S('text', { x: 0, y: narrow ? yy + 16 : yy + 24, class: 'rowlabel' }, svg, p.name);
    const by = narrow ? yy + 24 : yy + 10;
    S('rect', { x: px0, y: by, width: Math.max(1, X(p.mae) - px0), height: 16, class: 'c-wind' }, svg);
    S('text', { x: Math.min(X(p.mae) + 6, px1 - 40), y: by + 12.5, class: 'value' }, svg, num(p.mae));
    p.days.forEach(x => S('circle', { cx: X(x.mae_mw), cy: by + 28, r: 3, class: 'dot' }, svg));
  });
  host.replaceChildren(svg);
  const fill = (i, byKey) => {
    if (i == null) { sel.setAttribute('visibility', 'hidden'); i = 0; }
    else { sel.setAttribute('y', top + i * rowH - 3); sel.setAttribute('visibility', 'visible'); }
    const p = per[i], worst = p.days.reduce((a, x) => x.mae_mw > a.mae_mw ? x : a);
    ro(`${p.name}: `, `forecasts were off by ${num(p.mae)} MW on average (mean absolute error, ${num(p.n)} hourly forecasts over ${days.length} days). They ran ${num(Math.abs(p.bias))} MW too ${p.bias >= 0 ? 'high' : 'low'} on average. The worst day was ${dayLabel(worst.forecast_for_date, true)} at ${num(worst.mae_mw)} MW.`, byKey);
  };
  const idxAt = e => { const r = svg.getBoundingClientRect(); return Math.max(0, Math.min(per.length - 1, Math.floor((e.clientY - r.top - top) / rowH))); };
  wire(host, per.length, () => 0, fill, idxAt);
  fill(null);
  host.setAttribute('aria-label', `Bars and dots for four forecast horizons over ${days.length} days. Bars show the average error in MW; each dot is one day. Errors range from ${num(per[0].mae)} MW for forecasts made up to 6 hours ahead to ${num(per[3].mae)} MW for forecasts made more than 24 hours ahead. The same numbers are in the table below.`);
  tableFor($('err-table'), [['How far ahead'], ['Mean absolute error, MW', 1], ['Mean error, MW (forecast minus metered)', 1], ['Forecasts', 1]], per.map(p => [p.name, num(p.mae), num(p.bias), num(p.n)]));
}

/* ------------------------------------------------------------------ chart 5: frequency */

function drawFreq(days) {
  if (M.failed.has('freq')) return showChart('freq', UPDATING);
  if (!days.some(d => d.freq)) return showChart('freq', noData('frequency'));
  showChart('freq', null);
  const host = $('freq-plot'), ro = readoutFn($('freq-readout'));
  const H = innerWidth < 640 ? 150 : 170;
  const fill = (d, byKey) => {
    const lead = `${dayLabel(d.date, true)}: `;
    if (!d.freq) return ro(lead, statusText(d), byKey);
    const s = d.freq.secs, t = s >= 120 ? `${num(s / 60, 1)} minutes` : `${s} seconds`;
    ro(lead, `${s ? `outside 49.8 to 50.2 Hz for ${t}` : 'inside 49.8 to 50.2 Hz all day'}. Lowest ${num(d.freq.min, 2)} Hz, highest ${num(d.freq.max, 2)} Hz. ${statusText(d)}`, byKey);
  };
  const show = (i, byKey) => { panel.setGuide(i); fill(days[i == null ? defaultIndex(days) : i], byKey); };
  const sc = niceScale(Math.max(10, ...days.map(d => d.freq ? d.freq.secs : 0)), 4);
  const panel = timePanel(host, days, {
    h: H, max: sc.max, ticks: ticksOf(sc), fmtTick: v => num(v), axis: true,
    draw(svg, d, i, g) {
      if (!d.freq) return null;
      const t = g.y(d.freq.secs);
      S('rect', { x: g.x0(i), y: t, width: g.bw, height: Math.max(1.5, g.base - t), class: 'c-ink' }, svg);
      return { top: Math.min(t, g.base - 1.5), bottom: g.base };
    },
  });
  wire(host, days.length, () => defaultIndex(days), show, e => panel.indexAt(e.clientX));
  show(null);
  const ok = days.filter(d => d.freq), worst = ok.reduce((a, d) => d.freq.secs > a.freq.secs ? d : a);
  host.setAttribute('aria-label', `Column chart, one column per day, ${dayLabel(days[0].date)} to ${dayLabel(days[days.length - 1].date)}: seconds each day that grid frequency was outside 49.8 to 50.2 Hz. The most was ${worst.freq.secs} seconds on ${dayLabel(worst.date)}; the lowest frequency on any day was ${num(Math.min(...ok.map(d => d.freq.min)), 2)} Hz. The same numbers are in the table below.`);
  tableFor($('freq-table'), [['Day'], ['Seconds outside 49.8 to 50.2 Hz', 1], ['Lowest, Hz', 1], ['Highest, Hz', 1], ['Note', 0, 1]],
    days.slice().reverse().map(d => [dayLabel(d.date, true), d.freq ? String(d.freq.secs) : '', d.freq ? num(d.freq.min, 2) : '', d.freq ? num(d.freq.max, 2) : '', noteOf(d)]));
}

/* ------------------------------------------------------------------ the rest of the page */

function gapKey(days) {
  const k = $('gapkey');
  k.replaceChildren();
  const glyph = kind => {
    const s = S('svg', { viewBox: '0 0 18 14', 'aria-hidden': 'true' });
    const id = 'k' + (++uid);
    if (kind === 'missing') {
      S('rect', { x: 0, y: 0, width: 18, height: 14, class: 'gap-band' }, s);
      S('rect', { x: 3.5, y: 4, width: 11, height: 9.5, class: 'gap-stub' }, s);
    }
    if (kind === 'incomplete') {
      const p = S('pattern', { id, width: 4, height: 4, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)' }, S('defs', {}, s));
      S('line', { x1: 0, y1: 0, x2: 0, y2: 4, class: 'hatch-line' }, p);
      S('rect', { x: 2, y: 1, width: 14, height: 13, class: 'c-wind' }, s);
      S('rect', { x: 2, y: 1, width: 14, height: 13, fill: `url(#${id})` }, s);
    }
    if (kind === 'today') {
      S('rect', { x: 2, y: 4, width: 14, height: 10, class: 'c-wind' }, s);
      S('rect', { x: 0.5, y: 2.5, width: 17, height: 11.5, class: 'today-edge' }, s);
    }
    return s;
  };
  const t = days.find(d => d.status === 'today');
  const items = [];
  if (days.some(d => d.status === 'missing')) items.push(['missing', 'No data for the day']);
  if (days.some(d => d.status === 'incomplete')) items.push(['incomplete', 'Some data missing for the day']);
  if (t) items.push(['today', `Today so far (${t.present} of ${t.expected} half hours)`]);
  for (const [kind, text] of items) {
    const s = el('span');
    s.append(glyph(kind), text);
    k.append(s);
  }
}

function banner(staleHours) {
  const slot = $('banner-slot');
  slot.replaceChildren();
  let v = null;
  const verdict = M.status && M.status.verdict;
  if (staleHours) {
    v = { state: 'fail', label: 'Out of date', heading: `No update for ${staleHours} hours.`, details: ['The hourly run may have stopped. The charts show the last data they received.'] };
  } else if (verdict && (verdict.state === 'warn' || verdict.state === 'fail')) {
    v = { state: verdict.state, label: verdict.state === 'warn' ? 'Pipeline status: warning' : 'Pipeline status: problem', heading: verdict.heading, details: verdict.details || [] };
  }
  if (!v) return;
  const b = el('div', { class: 'banner', 'data-state': v.state, role: 'status' });
  b.append(el('p', { class: 'label' }, v.label), el('h2', {}, v.heading), ...v.details.map(t => el('p', {}, t)));
  const link = el('p');
  link.append(el('a', { href: 'index.html' }, 'Open the pipeline status page'));
  b.append(link);
  slot.append(b);
}

function footer(full) {
  const f = $('footer');
  f.replaceChildren();
  const seen = new Set();
  const meta = M.meta;
  let credits = meta ? [...meta.attribution] : (M.status && M.status.attribution) || [];
  if (full) credits = credits.concat(...Object.keys(FILES).filter(k => M.files[k]).map(k => M.files[k].attribution));
  if (!credits.length) credits = [{ text: NOT_ENDORSED }];
  for (const a of credits) {
    if (seen.has(a.text)) continue;
    seen.add(a.text);
    const p = el('p', {}, a.text + ' ');
    if (a.source_url) p.append(el('a', { href: a.source_url }, new URL(a.source_url).hostname), ' ');
    if (a.url) p.append(el('a', { href: a.url }, a.licence));
    f.append(p);
  }
  if (!full) return;
  f.append(el('p', { class: 'foot-changes' }, 'Changes made to the data'));
  const ul = el('ul');
  for (const key of Object.keys(FILES)) {
    const file = M.files[key];
    const li = el('li');
    li.append(el('a', { href: 'data/' + FILES[key] }, FILES[key]), `: ${file ? file.changes : M.failed.has(key) ? 'this file is being updated.' : 'no data yet.'}`);
    ul.append(li);
  }
  ul.append(el('li', {}, 'In your browser: daily averages for the generation chart, daily lowest and highest frequency, and the averages for the chosen number of days.'));
  f.append(ul, el('p', {}, `Page data generated ${ukWhen(meta.generated_at)} (UK time).`));
}

function stopped(title, detailParts) { // the page is only a headline
  $('headline-title').textContent = title;
  $('headline-detail').replaceChildren(...detailParts);
  $('controls').hidden = true;
  $('gapkey').hidden = true;
  $('content').hidden = true;
  footer(false);
}

function render() {
  const days = rangeDates(M.range).map(dayModel);
  $('controls').hidden = false;
  $('gapkey').hidden = false;
  $('content').hidden = false;
  const empty = !Object.keys(FILES).some(k => M.files[k] && M.files[k].rows.length);
  const ht = $('headline-title'), hd = $('headline-detail');
  if (empty && !M.failed.size) {
    ht.textContent = 'No data to show yet.';
    hd.replaceChildren('The pipeline has not loaded any generation data. ', el('a', { href: 'index.html' }, 'Open the pipeline status page'));
  } else {
    const ok = days.filter(d => d.sumTotal);
    if (ok.length) {
      const share = 100 * ok.reduce((a, d) => a + d.sumWind, 0) / ok.reduce((a, d) => a + d.sumTotal, 0);
      const withDemand = ok.filter(d => d.demand != null), dem = withDemand.reduce((a, d) => a + d.demand, 0) / withDemand.length;
      const cs = days.filter(d => d.carbon != null), car = cs.reduce((a, d) => a + d.carbon, 0) / cs.length;
      ht.textContent = `Wind supplied ${num(share, 0)}% of GB's metered generation in the last ${M.range} days.`;
      hd.textContent = `Share of transmission-metered generation (most solar not included). Over the same days, demand averaged ${num(dem)} MW and carbon intensity averaged ${num(car)} gCO2/kWh (NESO forecast).`;
    } else {
      ht.textContent = M.failed.has('half') ? 'Chart data is being updated.' : `No generation data for the last ${M.range} days.`;
      hd.textContent = M.failed.has('half') ? 'Reload in a minute.' : '';
    }
  }
  gapKey(days);
  drawMix(days); drawWindCarbon(days); drawRegions(days); drawErr(days); drawFreq(days);
  footer(true);
}

function setRange(n, writeHash) {
  M.range = n;
  document.querySelectorAll('.range input').forEach(i => { i.checked = Number(i.value) === n; });
  if (writeHash) history.replaceState(null, '', `#d=${n}`);
  if (model) render();
}
const rangeFromHash = () => { const m = /^#d=(7|30|90)$/.exec(location.hash); return m ? Number(m[1]) : 30; };

async function start() {
  setRange(rangeFromHash(), false);
  document.querySelectorAll('.range input').forEach(i => i.addEventListener('change', () => setRange(Number(i.value), true)));
  addEventListener('hashchange', () => setRange(rangeFromHash(), false));

  const [metaResult, statusResult] = await Promise.allSettled([
    getJson('data/meta.json', { fresh: true }), getJson('status.json', { fresh: true }),
  ]);
  if (statusResult.status === 'fulfilled') M.status = statusResult.value; // without it there is just no banner
  if (metaResult.status === 'rejected') {
    const message = /returned HTTP (\d+)/.exec(String(metaResult.reason && metaResult.reason.message));
    const what = message ? `data/meta.json returned HTTP ${message[1]}.` : 'data/meta.json could not be fetched.';
    banner(0);
    return stopped('Dashboard data could not be loaded.', [`${what} Reload the page to try again. If it keeps failing, `, el('a', { href: 'index.html' }, 'open the pipeline status page'), '.']);
  }
  M.meta = metaResult.value;
  const age = (Date.now() - Date.parse(M.meta.generated_at)) / 3.6e6;
  if (M.meta.export_error) {
    banner(0);
    const why = EXPORT_ERRORS[M.meta.export_error] || EXPORT_ERRORS.other;
    return stopped('Dashboard data could not be updated.', [`The latest run could not write the chart data (${why}). The pipeline itself may still be running. The charts will return after the next successful hourly run. `, el('a', { href: 'index.html' }, 'Open the pipeline status page')]);
  }
  banner(age > STALE_HOURS ? Math.floor(age) : 0);
  const wanted = Object.keys(FILES).filter(k => {
    const entry = M.meta.files.find(f => f.name === FILES[k]);
    return !(entry && entry.missing); // a table that does not exist yet has no rows to fetch
  });
  const loaded = await Promise.all(wanted.map(k => getDataFile(FILES[k], M.meta.generated_at)));
  wanted.forEach((k, i) => { if (loaded[i]) M.files[k] = loaded[i]; else M.failed.add(k); });
  buildModel();
  render();
  if (typeof ResizeObserver === 'function') {
    let width = $('content').clientWidth, timer;
    new ResizeObserver(() => {
      const now = $('content').clientWidth;
      if (now === width || !now) return;
      width = now;
      clearTimeout(timer);
      timer = setTimeout(() => { if (model && !$('content').hidden) render(); }, 120);
    }).observe($('content'));
  }
}
start();
