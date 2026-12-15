"""The dashboard page (dashboard.html, dashboard-core.js, dashboard.js, dashboard.css): every
file it uses ships, it loads nothing from other sites, it has no inline code, it asks only for
status.json and data/*.json, it never puts text into the page as HTML, and its scripts are valid.
Like the status page, these are checks on the files. The calculations and wording are tested by
running them in node (test_dashboard_core.py); the look is checked in a browser (screenshots)."""
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from gridpipe import export
from gridpipe.status import PAGE_DIR, write_site
from tests.test_status_page import CSP, FONT_FILES, Page, css_urls

SECTIONS = ('mix', 'wc', 'region', 'err', 'freq')
# The columns the page reads, by file. They must be real columns of the export, and the
# script must use them.
COLUMNS_USED = {
    'halfhourly_90d.json': ['settlement_date', 'demand_mw', 'total_generation_mw', 'wind_mw',
                            'gas_mw', 'nuclear_mw', 'renewable_mw', 'gb_carbon_gco2_kwh'],
    'daily_summary.json': ['settlement_date', 'periods_present', 'periods_expected',
                           'wind_share_pct', 'avg_gb_carbon_gco2_kwh', 'peak_demand_mw'],
    'carbon_regional_daily.json': ['forecast_date', 'region_id', 'avg_gco2_kwh', 'min_gco2_kwh',
                                   'max_gco2_kwh', 'half_hours'],
    'wind_forecast_error_daily.json': ['forecast_for_date', 'horizon_bucket', 'forecasts',
                                       'mae_mw', 'bias_mw'],
    'frequency_halfhourly_90d.json': ['period_start', 'min_hz', 'max_hz', 'readings',
                                      'seconds_outside_operational_limits'],
}


@pytest.fixture
def site(tmp_path):
    out = tmp_path / 'site'
    write_site(out, {'generated_at': 'x'})
    return out


class Elements(HTMLParser):
    """Every start tag with its attributes, in order."""

    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def parse(path: Path) -> Page:
    page = Page()
    page.feed(path.read_text(encoding='utf-8'))
    return page


def elements(path: Path) -> list[tuple[str, dict]]:
    parser = Elements()
    parser.feed(path.read_text(encoding='utf-8'))
    return parser.tags


def script(site: Path) -> str:
    """All of the page's script: the core (calculations and wording) and the drawing code."""
    return '\n'.join(
        (site / name).read_text(encoding='utf-8') for name in ('dashboard-core.js', 'dashboard.js')
    )


def test_site_has_every_file_the_page_uses(site):
    page = parse(site / 'dashboard.html')
    assert [url for _, url in page.loads] == [
        'status.css', 'dashboard.css', 'dashboard-core.js', 'dashboard.js']
    for _, url in page.loads:
        assert (site / url).is_file(), url
    # Fonts come from status.css (linked first); dashboard.css adds none and uses no files.
    assert css_urls(site) and sorted(Path(u).name for u in css_urls(site)) == sorted(FONT_FILES)
    css = (site / 'dashboard.css').read_text(encoding='utf-8')
    assert not re.findall(r'url\(', css) and '@font-face' not in css
    # Every data file the script names is one the export writes, and the other way round.
    named = set(re.findall(r"""['"]([a-z0-9_]+\.json)['"]""", script(site))) - {'status.json'}
    assert named == {spec.name for spec in export.FILES}
    assert 'data/meta.json' in script(site) and 'status.json' in script(site)


def test_status_css_comes_before_dashboard_css_and_is_not_copied(site):
    html = (site / 'dashboard.html').read_text(encoding='utf-8')
    assert html.index('href="status.css"') < html.index('href="dashboard.css"')
    css = (site / 'dashboard.css').read_text(encoding='utf-8')
    root = css[css.index(':root'):css.index('}', css.index(':root'))]
    status_tokens = ('--paper', '--ink', '--ink-soft', '--wind', '--rule', '--empty', '--fault',
                     '--warn', '--body', '--head')
    for token in status_tokens:
        assert f'{token}:' not in root, f'{token} is defined in status.css, not here'
    for rule in (r'body \{', r'html \{', r'main \{', r'footer \{', r'table \{', r'\.readout',
                 r'\.note \{', r'\.masthead \{'):
        assert not re.search(rf'^{rule}', css, re.M), rule


def test_csp_is_the_same_as_the_status_page(site):
    page, index = parse(site / 'dashboard.html'), parse(site / 'index.html')
    assert page.csp == index.csp == CSP
    assert page.order[0] == 'csp'
    assert 'unsafe-inline' not in page.csp and 'unsafe-eval' not in page.csp and '*' not in page.csp


def test_page_loads_nothing_from_other_sites(site):
    page = parse(site / 'dashboard.html')
    urls = [url for _, url in page.loads] + css_urls(site)
    assert urls and not [u for u in urls if re.match(r'(?i)(https?:)?//|[a-z]+:', u)]
    assert '@import' not in (site / 'dashboard.css').read_text(encoding='utf-8')
    js = script(site)
    for banned in ('XMLHttpRequest', 'WebSocket', 'EventSource', 'sendBeacon', 'import(',
                   'importScripts', 'Worker(', 'new Image', 'document.write'):
        assert banned not in js, banned
    # No address in the script at all (the SVG namespace is the one URL; it asks for nothing).
    addresses = set(re.findall(r"""['"`]((?:https?:)?//[^'"`]*)""", js))
    assert addresses == {'http://www.w3.org/2000/svg'}
    # Links on the page are only to this site and to the repository.
    for tag, attrs in elements(site / 'dashboard.html'):
        if tag == 'a':
            assert attrs['href'] in ('index.html', 'https://github.com/skeptre/gb-grid-pipeline')


def test_the_page_only_asks_for_status_json_and_data_files(site):
    js = script(site)
    assert js.count('fetch(') == 1  # one helper, getJson, does every request
    allowed = r"const ALLOWED_PATH = /\^\(status\\\.json\|data\\/\[a-z0-9_\]\+\\\.json\)\$/;"
    assert re.search(allowed, js)
    assert 'if (!ALLOWED_PATH.test(path)) throw' in js
    calls = re.findall(r'getJson\(\s*([^,)]+)', js.split('async function getJson')[1])
    assert set(calls) == {'`data/${name}`', "'data/meta.json'", "'status.json'"}
    # meta.json and status.json are never cached; data files carry the version of meta.json.
    assert "getJson('data/meta.json', { fresh: true })" in js
    assert "getJson('status.json', { fresh: true })" in js
    assert '?v=${encodeURIComponent(version)}' in js
    assert "cache: 'no-store'" in js
    # One retry, and then the chart says the data is being updated.
    assert 'attempt < 2' in js
    assert 'Data is being updated. Reload in a minute.' in js


def test_page_has_no_inline_script_or_style(site):
    page = parse(site / 'dashboard.html')
    assert page.inline_blocks == []
    assert page.bad_attributes == []
    js = script(site)
    # Text goes in as text; styles come from classes (heights: one class per chart).
    for banned in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'cssText',
                   "setAttribute('style'", 'setAttribute("style"', 'eval(', 'new Function',
                   'srcdoc', 'DOMParser'):
        assert banned not in js, banned
    assert not re.search(r'\.style\b', js)
    assert not re.search(r"""['"]style['"]\s*:""", js)
    css = (site / 'dashboard.css').read_text(encoding='utf-8')
    for chart in SECTIONS:
        assert re.search(rf'\.ph-{chart} \{{ min-height: \d+px; \}}', css), chart
        html = (site / 'dashboard.html').read_text(encoding='utf-8')
        assert f'class="placeholder ph-{chart}"' in html


def test_page_script_is_valid_javascript():
    node = shutil.which('node')
    if node is None:
        if os.environ.get('CI') == 'true':
            pytest.fail('node is needed to check the page script, and CI has none')
        pytest.skip('node is not installed')
    for name in ('dashboard-core.js', 'dashboard.js'):
        result = subprocess.run([node, '--check', str(PAGE_DIR / name)],
                                capture_output=True, text=True)
        assert result.returncode == 0, (name, result.stderr)


def test_the_core_has_no_access_to_the_page_or_the_network(site):
    core = (site / 'dashboard-core.js').read_text(encoding='utf-8')
    core = re.sub(r'/\*.*?\*/', '', core, flags=re.S)  # the comment says what it does not do
    for banned in ('document', 'window', 'location', 'history', 'fetch', 'innerWidth',
                   'createElement', 'localStorage', 'setTimeout', 'addEventListener'):
        assert not re.search(rf'\b{banned}\b', core), banned
    assert core.count('const DashboardCore = ') == 1  # the one global
    assert re.search(r'^const DashboardCore', core, re.M)


def test_masthead_links_go_both_ways(site):
    assert 'href="dashboard.html"' in (site / 'index.html').read_text(encoding='utf-8')
    hrefs = [a['href'] for tag, a in elements(site / 'dashboard.html') if tag == 'a']
    assert 'index.html' in hrefs and 'https://github.com/skeptre/gb-grid-pipeline' in hrefs
    # The status page still loads exactly what it did.
    assert {url for _, url in parse(site / 'index.html').loads} == {'status.css', 'status.js'}


def test_every_chart_has_a_text_alternative_and_a_table(site):
    tags = elements(site / 'dashboard.html')
    by_id = {a['id']: (t, a) for t, a in tags if 'id' in a}
    js = script(site)
    for chart in SECTIONS:
        _, plot = by_id[f'{chart}-plot']
        assert plot['role'] == 'group' and plot['aria-roledescription'] == 'chart'
        assert plot['tabindex'] == '0'
        assert plot['aria-describedby'] == f'{chart}-readout' and f'{chart}-readout' in by_id
        details = by_id[f'{chart}-details'][0]
        assert details == 'details'
        _, wrap = by_id[f'{chart}-table']
        assert wrap['tabindex'] == '0' and wrap['role'] == 'region' and wrap.get('aria-label')
        # The text alternative is built from the data, and the table is a real table.
        assert re.search(rf"\$\('{chart}-plot'\)|\bbox\b.*setAttribute\('aria-label'", js, re.S)
        assert f"tableFor($('{chart}-table')" in js
    assert js.count("setAttribute('aria-label'") == 5
    assert js.count('The same numbers are in the table below.') == 5
    assert "el('table')" in js and "el('th', { scope: 'col'" in js
    assert 'Show these numbers as a table' in (site / 'dashboard.html').read_text(encoding='utf-8')


def test_svg_is_hidden_from_screen_readers_and_gaps_are_not_colour_alone(site):
    js = script(site)
    assert js.count("S('svg'") == js.count("'aria-hidden': 'true'") >= 4  # every svg is decoration
    for mark in ("'gap-band'", "'gap-stub'", "'mark-incomplete'", "'today-edge'", 'hatch-line'):
        assert mark in js or mark.strip("'") in js, mark
    css = (site / 'dashboard.css').read_text(encoding='utf-8')
    assert 'stroke-dasharray' in css and 'forced-colors' in css
    assert 'prefers-reduced-motion' not in js and 'animation' not in css  # nothing moves


def test_the_range_control_is_three_native_radios(site):
    tags = elements(site / 'dashboard.html')
    radios = [a for t, a in tags if t == 'input']
    assert [(a['type'], a['name'], a['value']) for a in radios] == [
        ('radio', 'range', '7'), ('radio', 'range', '30'), ('radio', 'range', '90')]
    assert any(a.get('role') == 'radiogroup' for t, a in tags)
    js = script(site)
    assert '#d=${n}' in js and r'/^#d=(7|30|90)$/' in js


def test_no_price_before_market_files_exist(site):
    html = (site / 'dashboard.html').read_text(encoding='utf-8')
    for text in (html, script(site), (site / 'dashboard.css').read_text(encoding='utf-8')):
        assert not re.search(r'(?i)price|£|\bGBP\b|market', text)
    assert 'price' not in [spec.name for spec in export.FILES]


def test_copy_rules(site):
    html, js = (site / 'dashboard.html').read_text(encoding='utf-8'), script(site)
    for text in (html, js):
        assert not re.search(r'(?i)real-time|realtime|(?<!aria-)\blive\b', text)
        assert 'endorsed' not in text.replace('not endorsed', '')
    # Carbon is a forecast, never a measurement.
    assert 'NESO forecast' in html and 'NESO forecast' in js
    assert not re.search(r'(?i)measured (carbon|intensity)', html + js)
    # The spec's exact headline, detail and state texts.
    for text in ("Wind supplied ${num(share, 0)}% of GB's metered generation "
                 '${spanIn(days, range)}.',
                 'Share of transmission-metered generation (most solar not included).',
                 'Data starts ${dayLabel(model.first)}', 'Today: no data yet',
                 'Dashboard data could not be updated.', 'Dashboard data could not be loaded.',
                 'No data to show yet.', 'Loading data…', 'Open the pipeline status page',
                 'Pipeline status: warning', 'Pipeline status: problem', 'Changes made to the data',
                 'The hourly run may have stopped. The charts show the last data they received.',
                 'Flagged as incomplete by the data checks: all ${d.present} half hours are there, '
                 'but fewer fuel types reported than the day before.',
                 'Some data is missing: ${d.present} of ${d.expected} half hours.',
                 'Today so far (${t.present} of ${t.expected} half hours)'):
        assert text in js or text in html, text
    # The banner is not shown for an ok verdict: it is built only for warn or fail.
    assert "verdict.state === 'warn' || verdict.state === 'fail'" in js


def test_the_page_uses_only_columns_the_export_writes(site):
    js = script(site)
    for spec in export.FILES:
        for column in COLUMNS_USED[spec.name]:
            assert column in spec.columns, (spec.name, column)
            assert column in js, (spec.name, column)
    # Row charts keep the horizon order of the spec, not the file's order.
    assert js.index("'0-6h'") < js.index("'6-12h'") < js.index("'12-24h'") < js.index("'24h+'")


def test_the_five_charts_are_drawn_without_a_library(site):
    js = script(site)
    assert js.count("createElementNS(SVGNS") == 1 and 'uPlot' not in js and 'import ' not in js
    for fn in ('drawMix', 'drawWindCarbon', 'drawRegions', 'drawErr', 'drawFreq'):
        assert f'function {fn}(' in js
