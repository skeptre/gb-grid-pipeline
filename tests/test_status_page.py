"""The public page: every file it uses ships, it loads nothing from other sites, it has
no inline code (so the content security policy can be strict), and its script is valid.
These are checks on the files; the look of the page is checked in a browser by the owner."""
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from gridpipe.status import PAGE_DIR, attribution, write_site
from tests.conftest import REPO_ROOT

FONT_FILES = [
    'barlow-latin-400-normal.woff2',
    'barlow-latin-500-normal.woff2',
    'barlow-latin-600-normal.woff2',
    'barlow-semi-condensed-latin-500-normal.woff2',
    'barlow-semi-condensed-latin-600-normal.woff2',
    'barlow-semi-condensed-latin-700-normal.woff2',
]
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'"
)


class Page(HTMLParser):
    """What index.html loads, and what inline code it holds."""

    def __init__(self):
        super().__init__()
        self.loads: list[tuple[str, str]] = []  # (tag, url): things the browser fetches
        self.order: list[str] = []  # tags in order, to find the CSP before the first load
        self.csp: str | None = None
        self.inline_blocks: list[str] = []
        self.bad_attributes: list[str] = []
        self._tag = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        self._tag = tag
        if tag == 'meta' and attributes.get('http-equiv', '').lower() == 'content-security-policy':
            self.csp = attributes.get('content')
            self.order.append('csp')
        elif tag in ('link', 'script', 'img', 'iframe', 'source', 'video', 'audio', 'object',
                     'embed'):
            url = attributes.get('href') or attributes.get('src')
            if url:
                self.loads.append((tag, url))
            self.order.append(tag)
        if tag == 'style' or (tag == 'script' and 'src' not in attributes):
            self.inline_blocks.append(tag)
        for name in attributes:
            if name == 'style' or name.startswith('on'):
                self.bad_attributes.append(f'{tag} {name}')

    def handle_data(self, data):
        if self._tag in ('style', 'script') and data.strip():
            self.inline_blocks.append(f'{self._tag} with content')


@pytest.fixture
def site(tmp_path):
    out = tmp_path / 'site'
    write_site(out, {'generated_at': 'x'})
    return out


def parse_index(site: Path) -> Page:
    page = Page()
    page.feed((site / 'index.html').read_text(encoding='utf-8'))
    return page


def css_urls(site: Path) -> list[str]:
    return re.findall(r'url\(\s*[\'"]?([^\'")\s]+)', (site / 'status.css').read_text())


def test_site_has_every_file_the_page_uses(site):
    page = parse_index(site)
    assert {url for _, url in page.loads} == {'status.css', 'status.js'}
    for _, url in page.loads:
        assert (site / url).is_file(), url
    for url in css_urls(site):
        assert (site / url).is_file(), url
    assert sorted(path.name for path in (site / 'fonts').glob('*.woff2')) == sorted(FONT_FILES)
    assert 'SIL Open Font License' in (site / 'fonts' / 'OFL.txt').read_text(encoding='utf-8')
    assert (site / 'status.json').is_file()
    # The six fonts the CSS asks for are exactly the six that ship.
    assert sorted(Path(url).name for url in css_urls(site)) == sorted(FONT_FILES)


def test_page_loads_nothing_from_other_sites(site):
    page = parse_index(site)
    urls = [url for _, url in page.loads] + css_urls(site)
    assert urls and not [url for url in urls if re.match(r'(?i)(https?:)?//|[a-z]+:', url)]
    assert '@import' not in (site / 'status.css').read_text()
    script = (site / 'status.js').read_text()
    assert not re.findall(r'fetch\(\s*[\'"`](?:https?:)?//', script)
    # The policy is exactly this, it comes before anything is loaded, and it is not loosened.
    assert page.csp == CSP
    assert page.order[0] == 'csp'
    assert 'unsafe-inline' not in page.csp and 'unsafe-eval' not in page.csp
    assert '*' not in page.csp and 'http' not in page.csp


def test_page_has_no_inline_script_or_style(site):
    page = parse_index(site)
    assert page.inline_blocks == []
    assert page.bad_attributes == []
    script = (site / 'status.js').read_text()
    assert "setAttribute('style'" not in script and 'setAttribute("style"' not in script
    assert 'cssText' not in script  # set each property instead
    assert 'innerHTML' not in script and 'eval(' not in script


def test_page_script_is_valid_javascript():
    node = shutil.which('node')
    if node is None:
        if os.environ.get('CI') == 'true':
            pytest.fail('node is needed to check the page script, and CI has none')
        pytest.skip('node is not installed')
    result = subprocess.run(
        [node, '--check', str(PAGE_DIR / 'status.js')], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_today_bars_are_scaled_to_generation():
    script = (PAGE_DIR / 'status.js').read_text(encoding='utf-8')
    assert 'p.total_generation_mw / SCALE_MW' in script
    assert 'demand_mw / SCALE_MW' not in script
    assert 'Its height is metered generation, and the blue part is wind.' in script
    assert 'Its height is metered generation, and the blue part is wind.' in (
        PAGE_DIR / 'index.html'
    ).read_text(encoding='utf-8')
    # A half hour without metered generation is drawn as "not loaded yet".
    assert 'p.total_generation_mw == null' in script


def test_attribution_credits_neso_with_a_link_and_changes():
    credits = {entry['text']: entry for entry in attribution(2026)}
    carbon = next(e for t, e in credits.items() if t.startswith('Carbon intensity forecasts'))
    assert 'NESO Carbon Intensity API' in carbon['text']
    assert 'Changes were made: the forecasts are matched to half hours and averaged by day.' in (
        carbon['text']
    )
    assert carbon['source_url'] == 'https://carbonintensity.org.uk/'
    assert (carbon['licence'], carbon['url']) == (
        'CC BY 4.0', 'https://creativecommons.org/licenses/by/4.0/'
    )
    open_data = credits['Supported by National Energy SO Open Data.']
    assert (open_data['licence'], open_data['url']) == (
        'NESO Open Data Licence', 'https://www.neso.energy/data-portal/NESO-open-licence'
    )
    assert credits['Contains BMRS data © Elexon Limited copyright and database right 2026.'][
        'url'
    ].startswith('https://www.elexon.co.uk/')
    # The README says the same.
    readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
    section = readme[readme.index('## Data licences'):]
    for needed in ('Changes were made', 'https://carbonintensity.org.uk/', 'CC BY 4.0',
                   'Supported by National Energy SO Open Data',
                   'https://www.neso.energy/data-portal/NESO-open-licence'):
        assert needed in section


# --- Contrast of text -------------------------------------------------------------------
# Every colour the style sheets use for text, against the page background (--paper), must
# reach 4.5:1 (WCAG AA for small text). A static check on the CSS: it reads the colour
# tokens and the rules that set text colour (`color:`, and `fill:` on svg text classes).
# Rules that also set a background are skipped: they are the inverse (paper on ink) and are
# checked against that background instead. The one allowance is the large warning headline,
# which only needs 3:1 (WCAG large text: 24px or more, here 2rem to 3.25rem and bold).
SVG_TEXT = ('.tick', '.rowlabel', '.value', '.group-label')
LARGE_TEXT = ('.verdict[data-state="warn"] h2',)


def _luminance(hex_colour):
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _text_colours():
    css_dir = PAGE_DIR
    sheets = [(css_dir / 'status.css').read_text(encoding='utf-8')]
    if (css_dir / 'dashboard.css').exists():
        sheets.append((css_dir / 'dashboard.css').read_text(encoding='utf-8'))
    tokens = {}
    for sheet in sheets:
        for root in re.findall(r':root\s*\{([^}]*)\}', sheet):
            tokens.update(re.findall(r'(--[\w-]+):\s*(#[0-9a-fA-F]{6})\b', root))
    used = []  # (selector, token)
    for sheet in sheets:
        sheet = re.sub(r'/\*.*?\*/', '', sheet, flags=re.S)
        for selector, body in re.findall(r'([^{}@]+)\{([^{}]*)\}', sheet):
            selector = ' '.join(selector.split())
            if 'background' in body:
                continue
            is_svg_text = any(name in selector for name in SVG_TEXT)
            for prop, token in re.findall(r'(?<![-\w])(color|fill):\s*var\((--[\w-]+)\)', body):
                if prop == 'fill' and not is_svg_text:
                    continue  # a mark, not text
                used.append((selector, token))
    return tokens, used


def test_every_text_colour_reaches_4_5_to_1_on_paper():
    tokens, used = _text_colours()
    assert used, 'no text colours found: the check is not reading the style sheets'
    too_faint = [
        (selector, token, round(_contrast(tokens[token], tokens['--paper']), 2))
        for selector, token in used
        if selector not in LARGE_TEXT and _contrast(tokens[token], tokens['--paper']) < 4.5
    ]
    assert too_faint == []
    # The allowance is for large text only: it must stay large and bold.
    css = (PAGE_DIR / 'status.css').read_text(encoding='utf-8')
    assert 'font-size: clamp(2rem' in css and 'font-weight: 700' in css
    for selector in LARGE_TEXT:
        token = dict(used)[selector]
        assert _contrast(tokens[token], tokens['--paper']) >= 3.0


def test_late_is_not_shown_by_amber_text_alone():
    css = (PAGE_DIR / 'status.css').read_text(encoding='utf-8')
    rule = re.search(r'td\.late\s*\{([^}]*)\}', css).group(1)
    assert '--warn' not in re.findall(r'(?<![-\w])color:\s*var\((--[\w-]+)\)', rule)
    assert 'var(--warn)' in rule  # the amber is still there, as a marker


def test_the_contrast_check_really_fails_on_a_faint_text_colour(tmp_path, monkeypatch):
    # A guard on the guard: with --ink-soft at 3.6:1 (between 3 and 4.5) the check above must
    # fail. If someone lowers its threshold, drops the colours it reads or stops it reading the
    # style sheets, this test fails instead of the page quietly getting harder to read.
    page = tmp_path / 'page'
    shutil.copytree(PAGE_DIR, page)
    css = page / 'status.css'
    text = css.read_text(encoding='utf-8')
    faint = re.sub(r'(--ink-soft:\s*)#[0-9a-fA-F]{6}', r'\1#6f7c8a', text)
    assert faint != text
    css.write_text(faint, encoding='utf-8')
    assert 3.0 < _contrast('#6f7c8a', '#e8edf1') < 4.5
    monkeypatch.setitem(globals(), 'PAGE_DIR', page)
    with pytest.raises(AssertionError):
        test_every_text_colour_reaches_4_5_to_1_on_paper()
    monkeypatch.undo()
    test_every_text_colour_reaches_4_5_to_1_on_paper()  # the real style sheets still pass
