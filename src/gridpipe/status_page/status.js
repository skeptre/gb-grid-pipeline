'use strict';

const SOURCE_NAMES = {
  fuelhh: ['Generation by fuel type', 'Elexon FUELHH'],
  demand: ['Demand outturn', 'Elexon INDO and ITSDO'],
  windfor: ['Wind forecasts', 'Elexon WINDFOR'],
  freq: ['Grid frequency', 'Elexon FREQ, every 15 s'],
  carbon_regional: ['Regional carbon intensity', 'NESO forecast, 18 regions'],
};
const STALE_AFTER_HOURS = 2;
const SCALE_MW = 50000; // fixed scale, so different days look comparable

const uk = (iso, opts) => new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/London', ...opts })
  .format(new Date(iso));
const ukTime = iso => uk(iso, { hour: '2-digit', minute: '2-digit' });
const ukWhen = iso => uk(iso, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const n = value => value == null ? 'not available' : Number(value).toLocaleString('en-GB');

function ago(iso) {
  const minutes = Math.round((Date.now() - new Date(iso)) / 60000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} h ${minutes % 60} min ago`;
  return `${Math.floor(hours / 24)} days ago`;
}

function el(tag, attrs = {}, text) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'class') node.className = value;
    else if (key === 'style') node.style.cssText = value;
    else node.setAttribute(key, value);
  }
  if (text != null) node.textContent = text;
  return node;
}

function verdict(s) {
  const box = document.getElementById('verdict');
  const title = document.getElementById('verdict-title');
  const detail = document.getElementById('verdict-detail');
  const run = s.last_run;
  const hoursOld = (Date.now() - new Date(s.generated_at)) / 3.6e6;
  let state = 'ok';
  let heading = 'Running normally. The data is up to date.';
  const parts = [];

  if (!run) {
    state = 'warn';
    heading = 'No runs recorded yet.';
  } else if (hoursOld > STALE_AFTER_HOURS) {
    state = 'fail';
    heading = `No update for ${Math.floor(hoursOld)} hours.`;
    parts.push('The hourly run has stopped reporting. This page shows the last data it received.');
  } else if (run.status === 'running') {
    state = 'fail';
    heading = 'The last run has not finished.';
    parts.push('It may have been cancelled or lost its connection. The next hourly run starts fresh.');
  } else if (run.status === 'failed') {
    state = 'fail';
    heading = 'The last run failed.';
  } else if (s.dbt && (s.dbt.failed || s.dbt.errored)) {
    state = 'fail';
    heading = `Data loaded, but ${s.dbt.failed + s.dbt.errored} data tests failed.`;
  } else if (s.dbt && s.dbt.warned) {
    state = 'warn';
    heading = `Running, with ${s.dbt.warned} data test warning${s.dbt.warned > 1 ? 's' : ''}.`;
  }

  box.dataset.state = state;
  title.textContent = heading;
  detail.replaceChildren();
  if (run) {
    const took = run.duration_s != null ? `, took ${Math.floor(run.duration_s / 60)} min ${run.duration_s % 60} s` : '';
    parts.unshift(`Last run ${ukWhen(run.started_at)} (${ago(run.started_at)})${took}, ` +
                  `${n(run.rows_inserted)} new rows.`);
  }
  detail.append(parts.join(' ') + ' ');
  if (run && run.ci_run_url) detail.append(el('a', { href: run.ci_run_url }, 'Open the run log'));
  if (run && run.status === 'failed' && run.error_message) {
    detail.append(el('span', { class: 'error' }, ` ${run.error_message}`));
  }
}

function today(s) {
  const t = s.today;
  const bars = document.getElementById('bars');
  const readout = document.getElementById('readout');
  if (!t) return;
  bars.style.setProperty('--periods', t.expected_periods);
  const byPeriod = new Map(t.periods.map(p => [p.period, p]));
  const clock = { 46: ' The clocks go forward today, so it has 46 half hours.',
                  50: ' The clocks go back today, so it has 50 half hours.' }[t.expected_periods] || '';
  document.getElementById('today-note').textContent =
    'Each bar is one settlement period. Its height is national demand, and the blue part is ' +
    'wind generation.' + clock;

  const describe = p => {
    const carbon = p.gb_carbon_gco2_kwh != null ? `, carbon ${p.gb_carbon_gco2_kwh} g/kWh (forecast)` : '';
    return [`Period ${p.period}, from ${ukTime(p.start_time)}: `,
            `demand ${n(p.demand_mw)} MW, wind ${p.wind_share_pct ?? 'not available'}% of metered generation${carbon}.`];
  };
  const show = p => {
    const [lead, rest] = describe(p);
    readout.replaceChildren(el('strong', {}, lead), rest);
  };

  bars.replaceChildren();
  let latest = null;
  for (let period = 1; period <= t.expected_periods; period++) {
    const p = byPeriod.get(period);
    if (!p || p.demand_mw == null) {
      bars.append(el('div', { class: 'bar pending', role: 'listitem',
                              'aria-label': `Period ${period}: not loaded yet` }));
      continue;
    }
    latest = p;
    const height = Math.min(100, 100 * p.demand_mw / SCALE_MW);
    const windShare = Math.max(0, Math.min(1, (p.wind_mw || 0) / (p.total_generation_mw || 1)));
    const bar = el('div', { class: 'bar grow', role: 'listitem', tabindex: '0',
                            style: `--i:${period}`, 'aria-label': describe(p).join('') });
    const column = el('div', { style: `height:${height}%;display:flex;flex-direction:column-reverse` });
    column.append(el('div', { class: 'wind', style: `height:${windShare * 100}%` }),
                  el('div', { class: 'other', style: `height:${(1 - windShare) * 100}%` }));
    bar.style.justifyContent = 'flex-start';
    bar.append(column);
    bar.addEventListener('mouseenter', () => show(p));
    bar.addEventListener('focus', () => show(p));
    bars.append(bar);
  }
  if (latest) show(latest);
  else readout.textContent = 'No half hours loaded for today yet.';
}

function runs(s) {
  const strip = document.getElementById('runs');
  const list = s.recent_runs || [];
  strip.replaceChildren(...list.map(r => el('span', {
    class: r.status, title: `${ukWhen(r.started_at)}: ${r.status}`,
  })));
  const failed = list.filter(r => r.status === 'failed').length;
  strip.setAttribute('aria-label', `${list.length} recent runs, ${failed} failed`);
  document.getElementById('runs-note').textContent = list.length
    ? `The last ${list.length} runs, oldest on the left. ${failed ? `${failed} failed, shown in red.` : 'None failed.'}`
    : 'No runs yet.';
}

function sources(s) {
  const body = document.getElementById('sources');
  body.replaceChildren(...s.sources.map(src => {
    const [name, detail] = SOURCE_NAMES[src.name] || [src.name, ''];
    const row = el('tr');
    const first = el('td', {}, name);
    first.append(el('span', { class: 'sub' }, detail));
    const lastNew = src.last_new_rows_at;
    const late = lastNew && (Date.now() - new Date(lastNew)) / 3.6e6 > 6;
    const covers = el('td', late ? { class: 'late' } : {}, src.newest_period ? ukWhen(src.newest_period) : 'no data');
    if (lastNew) covers.append(el('span', { class: 'sub' }, `new rows ${ago(lastNew)}`));
    row.append(first, covers,
               el('td', { class: 'num' }, n(src.rows_24h)),
               el('td', { class: 'num hide-small' }, n(src.revised_7d)));
    return row;
  }));
}

function checks(s) {
  const list = document.getElementById('checks');
  const items = [];
  if (s.dbt) {
    const bad = s.dbt.failed + s.dbt.errored;
    const li = el('li', bad ? { class: 'bad' } : {},
      `Data tests: ${s.dbt.passed} passed, ${s.dbt.warned} warnings, ${bad} failed. ` +
      `Pass rate over 7 days: ${s.dbt.pass_rate_7d ?? 'not available'}%.`);
    items.push(li);
    if (s.dbt.not_passing.length) {
      items.push(el('li', {}, `Not passing: ${s.dbt.not_passing.join(', ')}.`));
    }
  } else {
    items.push(el('li', {}, 'Data tests: no results recorded yet.'));
  }
  const q = s.quarantine;
  items.push(el('li', q.records_24h ? { class: 'bad' } : {}, q.records_24h
    ? `Quarantine: ${n(q.records_24h)} records set aside in the last 24 hours (` +
      q.reasons_24h.map(r => `${r.reason}: ${r.records}`).join(', ') + ').'
    : 'Quarantine: no records set aside in the last 24 hours.'));
  list.replaceChildren(...items);
}

function footer(s) {
  const foot = document.getElementById('footer');
  const lines = s.attribution.map(a => {
    const p = el('p', {}, a.text + ' ');
    if (a.url) p.append(el('a', { href: a.url }, a.licence));
    return p;
  });
  lines.push(el('p', {}, `Page data generated ${ukWhen(s.generated_at)} (UK time).`));
  foot.replaceChildren(...lines);
}

fetch('status.json', { cache: 'no-store' })
  .then(response => {
    if (!response.ok) throw new Error(`status.json returned HTTP ${response.status}`);
    return response.json();
  })
  .then(s => { verdict(s); today(s); runs(s); sources(s); checks(s); footer(s); })
  .catch(error => {
    document.getElementById('verdict').dataset.state = 'fail';
    document.getElementById('verdict-title').textContent = 'Status data could not be loaded.';
    document.getElementById('verdict-detail').textContent = `${error.message}. Reload the page to try again.`;
  });
