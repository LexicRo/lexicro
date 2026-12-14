"""lexicro.com's static page, served by nginx from site/ (see ops/nginx/lexicro.com.conf)."""
import re
from pathlib import Path

SITE = Path(__file__).resolve().parent.parent / "site"
INDEX = SITE / "index.html"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def test_index_exists():
    assert INDEX.is_file()


def test_every_font_url_exists():
    urls = re.findall(r"url\((fonts/[^)]+)\)", _html())
    assert urls, "no self-hosted font URLs found"
    missing = [u for u in urls if not (SITE / u).is_file()]
    assert missing == []


def test_font_licence_ships_with_fonts():
    assert (SITE / "fonts" / "OFL.txt").is_file()


def test_no_stale_phrases():
    html = _html()
    for phrase in ("Phase 2", "being worked out", "funding", "EdTech", "B1+",
                   "nothing for morphology", "updated August"):
        assert phrase not in html, phrase


def test_example_is_ascii():
    # The curl example must survive a Windows shell, which strips diacritics.
    bodies = re.findall(r"-d '(\{.*?\})'", _html())
    assert bodies, "no curl -d example found"
    for body in bodies:
        assert body.isascii(), body


def test_has_description_and_og_tags():
    html = _html()
    for tag in ('<meta name="description"', 'property="og:title"',
                'property="og:description"', 'property="og:url"'):
        assert tag in html, tag


def test_footer_names_the_operator():
    # Payment-provider review matches the site to the legal entity; the Terms page carries the
    # same name, address and CUI.
    html = _html()
    assert "Abolins Peter Andrew PFA" in html
    assert "CUI 49246963" in html
