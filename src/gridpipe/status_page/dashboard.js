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
const NOT_LOADED = 'Dashboard data could not be loaded.';
const {
  num, dayLabel, weekday, ukWhen, niceScale, ticksOf, SERIES, statusText, noteOf, defaultIndex,
} = DashboardCore;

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
let model = null; // built from M by DashboardCore.makeModel()

/* ------------------------------------------------------------------ drawing helpers */

let uid = 0;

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
  const fill = (d, byKey) => ro(`${dayLabel(d.date, true)}: `, DashboardCore.mixReadout(d), byKey);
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
  host.setAttribute('aria-label', DashboardCore.altMix(days));
  tableFor($('mix-table'), [['Day'], ['Wind, MW', 1], ['Other renewables, MW', 1], ['Nuclear, MW', 1], ['Gas, MW', 1], ['Other, MW', 1], ['Demand, MW', 1], ['Note', 0, 1]],
    days.slice().reverse().map(d => [dayLabel(d.date, true), ...(d.mix ? SERIES.map(([k]) => num(d.mix[k])) : ['', '', '', '', '']), d.demand != null ? num(d.demand) : '', noteOf(d)]));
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
    const d = days[i];
    ro(`${dayLabel(d.date, true)}: `, DashboardCore.wcReadout(d), byKey);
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
  box.setAttribute('aria-label', DashboardCore.altWindCarbon(days));
  tableFor($('wc-table'), [['Day'], ['Wind share, %', 1], ['Carbon, gCO2/kWh', 1], ['Note', 0, 1]],
    days.slice().reverse().map(d => [dayLabel(d.date, true), d.windShare != null ? num(d.windShare, 1) : '', d.carbon != null ? num(d.carbon) : '', DashboardCore.wcNote(d)]));
}

/* ------------------------------------------------------------------ chart 3: carbon by region */

function drawRegions(days) {
  if (M.failed.has('carbon')) return showChart('region', UPDATING);
  const st = DashboardCore.regionStats(model, days);
  if (!st.regions.length) return showChart('region', noData('regional carbon'));
  showChart('region', null);
  const host = $('region-plot'), ro = readoutFn($('region-readout'));
  const W0 = Math.floor(host.clientWidth), narrow = W0 < 560;
  const { regions, all, gb } = st;
  const sc = niceScale(Math.max(...all.map(r => r.max)), 5);
  const W = Math.max(280, W0), labelW = narrow ? 0 : 184, rowH = narrow ? 54 : 30, right = 40, top = 22, headH = 26;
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
    const yy = yRow(i), cy = yy + (narrow ? 36 : rowH / 2 - 1);
    S('text', { x: 0, y: narrow ? yy + 15 : cy + 5, class: 'rowlabel' }, svg, r.name);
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
    ro(`${r.name}: `, DashboardCore.regionReadout(r, st), byKey);
  };
  const idxAt = e => {
    const r = svg.getBoundingClientRect(), yy = e.clientY - r.top;
    let best = 0;
    all.forEach((_, i) => { if (yy >= yRow(i) - 4) best = i; });
    return best;
  };
  wire(host, all.length, () => 0, fill, idxAt);
  fill(null);
  host.setAttribute('aria-label', DashboardCore.altRegions(st));
  tableFor($('region-table'), [['Region'], ['Average, gCO2/kWh', 1], ['Lowest half hour', 1], ['Highest half hour', 1]], all.map(r => [r.name, num(r.avg), num(r.min), num(r.max)]));
}

/* ------------------------------------------------------------------ chart 4: wind forecast error */

function drawErr(days) {
  if (M.failed.has('err')) return showChart('err', UPDATING);
  const st = DashboardCore.errStats(model, days), per = st.per;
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
    ro(`${per[i].name}: `, DashboardCore.errReadout(per[i]), byKey);
  };
  const idxAt = e => { const r = svg.getBoundingClientRect(); return Math.max(0, Math.min(per.length - 1, Math.floor((e.clientY - r.top - top) / rowH))); };
  wire(host, per.length, () => 0, fill, idxAt);
  fill(null);
  host.setAttribute('aria-label', DashboardCore.altErr(st));
  tableFor($('err-table'), [['How far ahead'], ['Mean absolute error, MW', 1], ['Mean error, MW (forecast minus metered)', 1], ['Forecasts', 1]], per.map(p => [p.name, num(p.mae), num(p.bias), num(p.n)]));
}

/* ------------------------------------------------------------------ chart 5: frequency */

function drawFreq(allDays) {
  if (M.failed.has('freq')) return showChart('freq', UPDATING);
  if (!allDays.some(d => d.freq)) return showChart('freq', noData('frequency'));
  showChart('freq', null);
  const days = DashboardCore.freqDays(allDays); // gaps here come from the readings, not from the generation data
  const host = $('freq-plot'), ro = readoutFn($('freq-readout'));
  const H = innerWidth < 640 ? 150 : 170;
  const fill = (d, byKey) => ro(`${dayLabel(d.date, true)}: `, DashboardCore.freqReadout(d), byKey);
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
  host.setAttribute('aria-label', DashboardCore.altFreq(days));
  tableFor($('freq-table'), [['Day'], ['About seconds outside 49.8 to 50.2 Hz', 1], ['Lowest, Hz', 1], ['Highest, Hz', 1], ['Note', 0, 1]],
    days.slice().reverse().map(d => [dayLabel(d.date, true), d.freq ? String(d.freq.secs) : '', d.freq ? num(d.freq.min, 2) : '', d.freq ? num(d.freq.max, 2) : '', DashboardCore.freqNote(d)]));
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
  for (const [kind, text] of DashboardCore.keyItems(days, M.files.freq ? DashboardCore.freqDays(days) : [])) {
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

/* The credit lines. Drawn first, so that they show even if a chart fails to draw. */
function footer(full) {
  const f = $('footer');
  f.replaceChildren();
  for (const a of DashboardCore.credits(M.meta, M.status, full ? M.files : {}, full)) {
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
  f.append(ul, el('p', {}, `Page data generated ${ukWhen(M.meta.generated_at)} (UK time).`));
}

function stopped(title, detailParts) { // the page is only a headline
  $('headline-title').textContent = title;
  $('headline-detail').replaceChildren(...detailParts);
  $('controls').hidden = true;
  $('range-note').hidden = true;
  $('gapkey').hidden = true;
  $('content').hidden = true;
  footer(false);
}
const brokenPage = () => stopped(NOT_LOADED, ['The page could not use the data files. Reload the page to try again. If it keeps failing, ', el('a', { href: 'index.html' }, 'open the pipeline status page'), '.']);

function render() {
  footer(true);
  const days = DashboardCore.buildDays(model, M.range);
  $('controls').hidden = false;
  $('gapkey').hidden = false;
  $('content').hidden = false;
  const note = $('range-note');
  note.hidden = !model.first;
  if (model.first) note.textContent = `Data starts ${dayLabel(model.first)}`;
  const empty = !Object.keys(FILES).some(k => M.files[k] && M.files[k].rows.length);
  const ht = $('headline-title'), hd = $('headline-detail');
  if (empty && !M.failed.size) {
    ht.textContent = 'No data to show yet.';
    hd.replaceChildren('The pipeline has not loaded any generation data. ', el('a', { href: 'index.html' }, 'Open the pipeline status page'));
  } else {
    const h = DashboardCore.headline(days, M.range, M.failed.has('half'));
    ht.textContent = h.title;
    hd.textContent = h.detail;
  }
  gapKey(days);
  drawMix(days); drawWindCarbon(days); drawRegions(days); drawErr(days); drawFreq(days);
}
/* A page that fails half way shows the message, not a half-drawn page. */
function safeRender() {
  try { render(); } catch (error) { brokenPage(); }
}

function setRange(n, writeHash) {
  M.range = n;
  document.querySelectorAll('.range input').forEach(i => { i.checked = Number(i.value) === n; });
  if (writeHash) history.replaceState(null, '', `#d=${n}`);
  if (model) safeRender();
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
    return stopped(NOT_LOADED, [`${what} Reload the page to try again. If it keeps failing, `, el('a', { href: 'index.html' }, 'open the pipeline status page'), '.']);
  }
  M.meta = metaResult.value;
  if (M.meta.export_error) {
    banner(0);
    const why = EXPORT_ERRORS[M.meta.export_error] || EXPORT_ERRORS.other;
    return stopped('Dashboard data could not be updated.', [`The latest run could not write the chart data (${why}). The pipeline itself may still be running. The charts will return after the next successful hourly run. `, el('a', { href: 'index.html' }, 'Open the pipeline status page')]);
  }
  if (M.meta.schema_version !== DashboardCore.SCHEMA_VERSION) { // a page and data that do not match
    banner(0);
    return stopped(NOT_LOADED, ['These data files are in a format this page does not know. Reload the page to get the newest version. If it keeps failing, ', el('a', { href: 'index.html' }, 'open the pipeline status page'), '.']);
  }
  try {
    const age = (Date.now() - Date.parse(M.meta.generated_at)) / 3.6e6;
    banner(age > STALE_HOURS ? Math.floor(age) : 0);
    const wanted = Object.keys(FILES).filter(k => {
      const entry = M.meta.files.find(f => f.name === FILES[k]);
      return !(entry && entry.missing); // a table that does not exist yet has no rows to fetch
    });
    const loaded = await Promise.all(wanted.map(k => getDataFile(FILES[k], M.meta.generated_at)));
    wanted.forEach((k, i) => { if (loaded[i]) M.files[k] = loaded[i]; else M.failed.add(k); });
    model = DashboardCore.makeModel(M.meta, M.files);
    render();
  } catch (error) {
    model = null;
    return brokenPage();
  }
  if (typeof ResizeObserver === 'function') {
    let width = $('content').clientWidth, timer;
    new ResizeObserver(() => {
      const now = $('content').clientWidth;
      if (now === width || !now) return;
      width = now;
      clearTimeout(timer);
      timer = setTimeout(() => { if (model && !$('content').hidden) safeRender(); }, 120);
    }).observe($('content'));
  }
}
start();
