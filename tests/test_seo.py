"""Tests for search engine setup (tremor/seo.py).

The promises being tested:
- ownership tags appear only when set, and a pasted whole <meta> tag still works;
- odd input never ends up in the page or as a server route;
- the server answers Google's verification file only when it is set;
- every address in the built pages, robots.txt and sitemap uses TREMOR_SITE_URL;
- publishing pages built for another address is stopped;
- the live checkup catches a wrong canonical address.
"""
import re

import pytest
from starlette.testclient import TestClient

from tremor import config, seo, site, web

URL = "https://squallcast-test.onrender.com"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WAITLIST_DB", tmp_path / "waitlist.sqlite")
    monkeypatch.setattr(config, "OUTBOX_DIR", tmp_path / "outbox")
    monkeypatch.setattr(config, "LEDGER_PATH", tmp_path / "ledger.sqlite")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "prices.sqlite")
    monkeypatch.setattr(config, "SITE_DIR", tmp_path / "site")
    monkeypatch.setattr(config, "SITE_URL", URL)
    monkeypatch.setattr(config, "GOOGLE_SITE_VERIFICATION", "")
    monkeypatch.setattr(config, "BING_SITE_VERIFICATION", "")
    monkeypatch.setattr(config, "GOOGLE_VERIFICATION_FILE", "")
    monkeypatch.setenv("TREMOR_APP_DB_URL", f"sqlite:///{tmp_path / 'app.sqlite'}")
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(tmp_path / "riskmodel.npz"))
    web._hits.clear()
    return tmp_path


def home():
    return (config.SITE_DIR / "index.html").read_text()


@pytest.mark.parametrize("raw,expected", [
    ("abcDEF123_-xyz", "abcDEF123_-xyz"),
    ('<meta name="google-site-verification" content="abcDEF123_-xyz" />', "abcDEF123_-xyz"),
    ("  <meta name='msvalidate.01' content='0123456789ABCDEF'>  ", "0123456789ABCDEF"),
    ('abc"><script>alert(1)</script>', ""),
    ("short", ""),
    ("", ""),
    (None, ""),
])
def test_clean_token(raw, expected):
    assert seo.clean_token(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("google1234abcd5678ef90.html", "google1234abcd5678ef90.html"),
    (" https://example.com/google1234abcd.html ", "google1234abcd.html"),
    ("Google1234ABCD.html", "google1234abcd.html"),
    ("../etc/passwd", ""),
    ("google12.html/../x", ""),
    ("notgoogle1234.html", ""),
    ("", ""),
])
def test_clean_google_file(raw, expected):
    assert seo.clean_google_file(raw) == expected


def test_no_verification_tags_unless_set(env):
    site.build()
    assert "google-site-verification" not in home() and "msvalidate.01" not in home()


def test_verification_tags_on_every_page_when_set(env, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_SITE_VERIFICATION",
                        '<meta name="google-site-verification" content="Tok-en_12345678" />')
    monkeypatch.setattr(config, "BING_SITE_VERIFICATION", "0123456789ABCDEF")
    site.build()
    pages = list(config.SITE_DIR.rglob("index.html"))
    assert len(pages) > 3
    for p in pages:
        html = p.read_text()
        assert '<meta name="google-site-verification" content="Tok-en_12345678">' in html, p
        assert '<meta name="msvalidate.01" content="0123456789ABCDEF">' in html, p


def test_server_pages_get_the_tag_too(env, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_SITE_VERIFICATION", "Tok-en_12345678")
    from tremor.webapp.server import create_app
    c = TestClient(create_app(), base_url="https://testserver", follow_redirects=False)
    r = c.get("/methodology/portfolio-risk/")
    assert r.status_code == 200
    assert 'name="google-site-verification" content="Tok-en_12345678"' in r.text


def test_google_file_is_answered_only_when_set(env, monkeypatch):
    site.build()
    from tremor.webapp.server import create_app
    c = TestClient(create_app(), base_url="https://testserver", follow_redirects=False)
    assert c.get("/google1234abcd.html").status_code == 404

    monkeypatch.setattr(config, "GOOGLE_VERIFICATION_FILE", "google1234abcd.html")
    c = TestClient(create_app(), base_url="https://testserver", follow_redirects=False)
    r = c.get("/google1234abcd.html")
    assert r.status_code == 200
    assert r.text == "google-site-verification: google1234abcd.html"
    assert c.get("/google9999.html").status_code == 404


def check_addresses(root=None):
    root = root or config.SITE_DIR
    robots = (root / "robots.txt").read_text()
    assert f"Sitemap: {URL}/sitemap.xml" in robots
    assert re.search(r"(?im)^disallow:\s*/\s*$", robots) is None
    locs = re.findall(r"<loc>([^<]+)</loc>", (root / "sitemap.xml").read_text())
    assert f"{URL}/" in locs and f"{URL}/market/" in locs and f"{URL}/methodology/portfolio-risk/" in locs
    assert all(u.startswith(URL + "/") for u in locs)
    pages = list(root.rglob("*.html"))
    for p in pages:
        html = p.read_text()
        canon = seo.canonical_of(html)
        assert canon and canon.startswith(URL + "/"), p
        rel = "/" + p.parent.relative_to(root).as_posix().strip(".") + "/"
        assert canon == URL + rel.replace("//", "/"), p          # each page is canonical to itself
        assert "https://example.com" not in html, p
        for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
            for u in re.findall(r'https?://[^"\\\s]+', block):
                assert u.startswith(URL) or "schema.org" in u, (p, u)
    return pages


def test_every_address_uses_the_site_url(env):
    site.build()
    check_addresses()


def test_every_address_uses_the_site_url_with_ticker_pages(env, monkeypatch):
    from test_ticker_pages import fill_ledger, write_meta
    from tremor import tickerpages
    monkeypatch.delenv("TREMOR_TICKER_WAVES", raising=False)
    write_meta()
    monkeypatch.setattr(tickerpages, "INDEX_MIN_DAYS", 20)
    fill_ledger(30)
    pages = check_addresses(site.build())
    paths = {p.parent.relative_to(config.SITE_DIR).as_posix() for p in pages}
    assert "risk/aapl" in paths and "etf/spy" in paths and any(p.startswith("scorecard/log/") for p in paths)
    locs = (config.SITE_DIR / "sitemap.xml").read_text()
    assert f"{URL}/risk/aapl/" in locs


def test_sitemap_lists_only_indexable_pages(env):
    site.build()
    locs = set(re.findall(r"<loc>([^<]+)</loc>", (config.SITE_DIR / "sitemap.xml").read_text()))
    for p in config.SITE_DIR.rglob("index.html"):
        html = p.read_text()
        if 'name="robots" content="noindex' in html:
            assert seo.canonical_of(html) not in locs, p


def test_publishing_pages_built_for_another_address_is_stopped(env, monkeypatch, capsys):
    monkeypatch.setattr(config, "SITE_URL", seo.PLACEHOLDER_URL)
    site.build()
    assert seo.built_site_url(config.SITE_DIR) == "https://example.com"
    assert seo.main(["built-url", str(config.SITE_DIR), "--expect", URL]) == 1
    assert "Daily forecast" in capsys.readouterr().out
    monkeypatch.setattr(config, "SITE_URL", URL)
    site.build()
    assert seo.main(["built-url", str(config.SITE_DIR), "--expect", URL + "/"]) == 0


def _fetcher(client):
    def fetch(url):
        r = client.get(url.replace(URL, ""))
        return r.status_code, r.text, {k.lower(): v for k, v in r.headers.items()}
    return fetch


def test_live_checkup_passes_on_a_correct_site(env, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_VERIFICATION_FILE", "google1234abcd.html")
    site.build()
    from tremor.webapp.server import create_app
    c = TestClient(create_app(), base_url=URL, follow_redirects=True)
    results = seo.check(URL, google_file="google1234abcd.html", fetch=_fetcher(c))
    failed = [m for ok, m in results if not ok]
    assert not failed, failed


def test_live_checkup_catches_a_wrong_address(env, monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", seo.PLACEHOLDER_URL)
    site.build()
    from tremor.webapp.server import create_app
    c = TestClient(create_app(), base_url=URL, follow_redirects=True)
    failed = [m for ok, m in seo.check(URL, fetch=_fetcher(c)) if not ok]
    assert any("canonical" in m for m in failed)
    assert any("sitemap" in m for m in failed)
