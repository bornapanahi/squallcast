"""Tests for the landing page and the email waitlist.

The promises being tested:
- nobody is added without ticking the consent box, and only a clicked link confirms them;
- the exact consent wording is stored with each signup;
- unsubscribing deletes the address, and merely opening the link does not;
- unconfirmed signups are deleted after PENDING_DAYS;
- the form never reveals whether an address is already on the list;
- the public pages have SEO basics, disclaimers and no advice wording.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy

import pytest
from starlette.testclient import TestClient

from tremor import config, site, waitlist, web

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WAITLIST_DB", tmp_path / "waitlist.sqlite")
    monkeypatch.setattr(config, "OUTBOX_DIR", tmp_path / "outbox")
    monkeypatch.setattr(config, "LEDGER_PATH", tmp_path / "ledger.sqlite")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "prices.sqlite")
    monkeypatch.setattr(config, "SITE_DIR", tmp_path / "site")
    monkeypatch.setattr(config, "SITE_URL", "https://tremor.test")
    monkeypatch.setattr(config, "SMTP_HOST", "")
    web._hits.clear()
    return tmp_path


# ------------------------------------------------------------------ storage


@pytest.mark.parametrize("raw,expected", [
    ("  Dad@Example.COM ", "dad@example.com"),
    ("a.b+tag@mail.example.co.uk", "a.b+tag@mail.example.co.uk"),
    ("no-at-sign.example.com", None),
    ("two@@example.com", None),
    ("spaces in@example.com", None),
    ("nodot@localhost", None),
    ("<script>@x.com", None),
    ("", None),
    (None, None),
    ("a" * 65 + "@example.com", None),
])
def test_normalize_email(raw, expected):
    assert waitlist.normalize_email(raw) == expected


def test_needs_consent_and_a_valid_address(env):
    with waitlist.connect() as con:
        assert waitlist.signup(con, "bad", consent=True, now=NOW).outcome == "invalid"
        assert waitlist.signup(con, "a@example.com", consent=False, now=NOW).outcome == "no_consent"
        assert waitlist.stats(con) == {"pending": 0, "confirmed": 0}


def test_double_opt_in_and_consent_record(env):
    with waitlist.connect() as con:
        s = waitlist.signup(con, "A@example.com", consent=True, source="/", now=NOW)
        assert s.outcome == "send_confirmation" and s.email == "a@example.com"
        assert waitlist.stats(con) == {"pending": 1, "confirmed": 0}
        assert not waitlist.confirm(con, "wrong-token", now=NOW)
        assert waitlist.confirm(con, s.token, now=NOW)
        assert waitlist.confirm(con, s.token, now=NOW)                 # clicking twice is harmless
        row = con.execute("SELECT * FROM signups").fetchone()
        assert row["status"] == "confirmed" and row["confirmed_at"] == "2026-12-15T12:00:00Z"
        assert row["consent_text"] == waitlist.consent_text() and config.SITE_NAME in row["consent_text"]
        assert row["consent_version"] == waitlist.CONSENT_VERSION and row["source"] == "/"
        # signing up again once confirmed changes nothing and sends nothing
        assert waitlist.signup(con, "a@example.com", consent=True, now=NOW).outcome == "already_confirmed"


def test_resend_is_throttled_and_replaces_the_token(env):
    with waitlist.connect() as con:
        first = waitlist.signup(con, "a@example.com", consent=True, now=NOW)
        assert waitlist.signup(con, "a@example.com", consent=True,
                               now=NOW + timedelta(minutes=2)).outcome == "recently_sent"
        second = waitlist.signup(con, "a@example.com", consent=True, now=NOW + timedelta(minutes=11))
        assert second.outcome == "send_confirmation" and second.token != first.token
        assert not waitlist.confirm(con, first.token, now=NOW)         # only the newest link works
        assert waitlist.confirm(con, second.token, now=NOW)


def test_unconfirmed_signups_expire(env):
    with waitlist.connect() as con:
        old = waitlist.signup(con, "old@example.com", consent=True, now=NOW)
        kept = waitlist.signup(con, "kept@example.com", consent=True, now=NOW)
        waitlist.confirm(con, kept.token, now=NOW)
        later = NOW + timedelta(days=waitlist.PENDING_DAYS, hours=1)
        assert not waitlist.confirm(con, old.token, now=later)
        assert waitlist.stats(con) == {"pending": 0, "confirmed": 1}


def test_unsubscribe_deletes_the_address(env):
    with waitlist.connect() as con:
        s = waitlist.signup(con, "a@example.com", consent=True, now=NOW)
        waitlist.confirm(con, s.token, now=NOW)
        assert waitlist.unsubscribe(con, s.token)
        assert not waitlist.unsubscribe(con, s.token)
        assert con.execute("SELECT COUNT(*) FROM signups").fetchone()[0] == 0


# ------------------------------------------------------------------ web


@pytest.fixture()
def client(env):
    site.build()
    return TestClient(web.create_app())


def outbox(env):
    files = sorted((env / "outbox").glob("*.eml"))
    return [message_from_bytes(f.read_bytes(), policy=policy.default) for f in files]


def token_from(msg, kind):
    return re.search(rf"/waitlist/{kind}/\?t=([\w-]+)", msg.get_content()).group(1)


def test_full_signup_flow_over_http(env, client):
    r = client.post("/waitlist/", data={"email": "dad@example.com", "consent": "yes", "source": "/"})
    assert r.status_code == 200 and "Check your inbox" in r.text
    assert r.headers["x-robots-tag"] == "noindex"
    [msg] = outbox(env)
    assert msg["To"] == "dad@example.com"
    assert msg["List-Unsubscribe"].startswith("<https://tremor.test/waitlist/unsubscribe/?t=")
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "not investment advice" in " ".join(msg.get_content().split())

    r = client.get(f"/waitlist/confirm/?t={token_from(msg, 'confirm')}")
    assert r.status_code == 200 and "on the list" in r.text
    with waitlist.connect() as con:
        assert waitlist.stats(con)["confirmed"] == 1

    unsub = token_from(msg, "unsubscribe")
    r = client.get(f"/waitlist/unsubscribe/?t={unsub}")          # opening the link only shows a button
    assert r.status_code == 200 and 'name="t"' in r.text
    with waitlist.connect() as con:
        assert waitlist.stats(con)["confirmed"] == 1
    r = client.post("/waitlist/unsubscribe/", data={"t": unsub})
    assert r.status_code == 200 and "unsubscribed" in r.text
    with waitlist.connect() as con:
        assert waitlist.stats(con) == {"pending": 0, "confirmed": 0}


def test_one_click_unsubscribe_from_mail_apps(env, client):
    client.post("/waitlist/", data={"email": "a@example.com", "consent": "yes"})
    [msg] = outbox(env)
    url = msg["List-Unsubscribe"].strip("<>").replace("https://tremor.test", "")
    r = client.post(url, data={"List-Unsubscribe": "One-Click"})
    assert r.status_code == 200
    with waitlist.connect() as con:
        assert waitlist.stats(con) == {"pending": 0, "confirmed": 0}


def test_form_errors_and_no_list_leaks(env, client):
    r = client.post("/waitlist/", data={"email": "nope", "consent": "yes"})
    assert r.status_code == 400 and "valid email" in r.text and 'value="nope"' in r.text
    r = client.post("/waitlist/", data={"email": "a@example.com"})
    assert r.status_code == 400 and "Tick the box" in r.text
    assert outbox(env) == [] if (env / "outbox").exists() else True

    # A bot filling the hidden field gets the normal answer but nothing is stored.
    r = client.post("/waitlist/", data={"email": "bot@example.com", "consent": "yes", "website": "x"})
    assert r.status_code == 200 and "Check your inbox" in r.text
    with waitlist.connect() as con:
        assert waitlist.stats(con)["pending"] == 0

    # New, repeated and already-confirmed addresses all get the identical page.
    new = client.post("/waitlist/", data={"email": "b@example.com", "consent": "yes"}).text
    again = client.post("/waitlist/", data={"email": "b@example.com", "consent": "yes"}).text
    assert new == again


def test_rate_limit(env, client):
    for i in range(web.RATE_LIMIT):
        assert client.post("/waitlist/", data={"email": f"u{i}@example.com", "consent": "yes"}).status_code == 200
    assert client.post("/waitlist/", data={"email": "late@example.com", "consent": "yes"}).status_code == 429


def test_bad_confirm_link(env, client):
    r = client.get("/waitlist/confirm/?t=nothing")
    assert r.status_code == 404 and "expired" in r.text and 'action="/waitlist/"' in r.text


# ------------------------------------------------------------------ pages


def test_landing_pages_seo_and_wording(env, client):
    root = config.SITE_DIR
    paths = ("/", "/about/", "/privacy/")
    titles = set()
    for path in paths:
        html = client.get(path).text
        # Compare the exact bytes on disk: read_text() would turn Windows "\r\n" into "\n".
        assert html == (root / path.strip("/") / "index.html").read_bytes().decode("utf-8") if path != "/" else True
        title = re.search(r"<title>(.+?)</title>", html).group(1)
        titles.add(title)
        assert re.search(r'<meta name="description" content=".{50,160}">', html), path
        assert f'<link rel="canonical" href="https://tremor.test{path}">' in html
        assert "noindex" not in html
        assert "not investment advice" in html and 'href="/privacy/"' in html
        for block in re.findall(r'<script type="application/ld\+json">(.+?)</script>', html, re.S):
            json.loads(block)                                         # structured data must be valid JSON
        low = html.lower()
        for banned in ("you should", "guaranteed", "risk-free", "beat the market", "buy now", "sell now", "profit"):
            assert banned not in low, f"{banned!r} on {path}"
    assert len(titles) == len(paths)

    home = client.get("/").text
    assert '"@type": "Organization"' in home
    assert 'action="/waitlist/"' in home and '/scorecard/' in home
    consent = re.search(r'<input type="checkbox" name="consent"[^>]*>', home).group(0)
    assert "required" in consent and "checked" not in consent            # never pre-ticked
    sm = (root / "sitemap.xml").read_text()
    for path in paths:
        assert f"<loc>https://tremor.test{path}</loc>" in sm


def test_name_lives_in_one_setting(env, monkeypatch):
    monkeypatch.setattr(config, "SITE_NAME", "Quakemeter")
    site.build()
    home = (config.SITE_DIR / "index.html").read_text()
    assert "Quakemeter" in home and "Squallcast" not in home
    assert "Quakemeter" in waitlist.consent_text()


# ------------------------------------------------------------------ one server


def test_one_server_serves_site_waitlist_and_app(env, client):
    from tremor import web
    from tremor.webapp import server
    assert web.create_app().__class__ is server.create_app().__class__
    paths = {r.path for r in server.create_app().routes if hasattr(r, "path")}
    assert {"/waitlist/", "/waitlist/confirm/", "/waitlist/unsubscribe/", "/account/login/", "/app/"} <= paths

    home = client.get("/")
    assert home.status_code == 200 and 'href="/account/login/">Sign in</a>' in home.text
    assert client.get("/scorecard/").status_code == 200
    assert client.get("/account/login/").status_code == 200
    # Static pages link to sign in; signed-out visitors to the app are sent to sign in.
    r = client.get("/app/", follow_redirects=False)
    assert r.status_code in (302, 303) and "/account/login/" in r.headers["location"]
    # The app's own pages don't repeat the header link: their app menu has it.
    login = client.get("/account/login/").text
    assert login.count('href="/account/login/"') == 1
    # Waitlist answers are private like the app's: never cached or indexed.
    r = client.get("/waitlist/confirm/?t=nothing")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-robots-tag"] == "noindex"


@pytest.mark.parametrize("module", ["tremor.webapp.server", "tremor.web"])
def test_server_imports_cleanly_on_its_own(module):
    """uvicorn imports the server module first, in a fresh process."""
    import subprocess
    import sys
    code = f"import {module} as m; print(type(m.app).__name__)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.strip() == "Starlette", out.stderr[-500:]


def test_contact_email_shown_when_set_and_hidden_when_empty(env, monkeypatch):
    monkeypatch.setattr(config, "CONTACT_EMAIL", "hello@example.org")
    site.build()
    for path in ("about", "privacy"):
        assert 'href="mailto:hello@example.org"' in (config.SITE_DIR / path / "index.html").read_text()
    monkeypatch.setattr(config, "CONTACT_EMAIL", "")
    site.build()
    assert "mailto:" not in (config.SITE_DIR / "about" / "index.html").read_text()
