"""Tests for the weekly market risk recap.

The promises being tested:
- a recap is written on Friday once that day's forecasts are logged (or, after a
  Friday holiday, once the market has reopened), exactly once per week;
- a written recap can never be changed or deleted, and its fingerprint verifies;
- it depends only on data dated on or before its Friday, so later runs do not alter it;
- its wording never gives advice, predicts a direction, or addresses the reader;
- the pages have SEO basics (title, description, canonical, sitemap, feed).
"""
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from tremor import ledger, live, recap, site

TICKERS = ["SPY", "QQQ", "TLT", "GLD", "XLK", "XLE", "XLF", "XLU", "AAA", "BBB", "CCC"]


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def evening(day: str) -> datetime:
    """23:00 UTC: after the 16:15 New York close buffer, before the next open."""
    d = pd.Timestamp(day)
    return utc(d.year, d.month, d.day, 23, 0)


def log_day(con, day: str, scale: float, seed: int):
    rng = np.random.default_rng(seed)
    rows = []
    for i, t in enumerate(TICKERS):
        base = 0.02 * (1 + i / 10) * scale
        for h in (5, 21):
            for m in live.MODELS:
                rows.append(dict(as_of=day, ticker=t, horizon=h, model=m,
                                 sigma=base * np.sqrt(h / 5) * rng.uniform(0.9, 1.1), mult90=1.7))
    return ledger.append_run(con, pd.DataFrame(rows), method_version=live.METHOD_VERSION,
                             data_source="test", code_version="test", now=evening(day))


def score_window(con, as_of: str, end_date: str, seed: int, h: int = 5):
    """Record outcomes for every forecast made on `as_of` at horizon h."""
    rng = np.random.default_rng(seed)
    f = pd.read_sql("SELECT * FROM forecasts WHERE as_of = ? AND horizon = ?", con, params=(as_of, h))
    z = rng.standard_normal(len(f)) * 1.1
    ret = z * f["sigma"].to_numpy()
    out = f.assign(end_date=end_date, status="scored", realized_var=ret ** 2, realized_ret=ret,
                   inside90=(np.abs(ret) <= f["mult90"] * f["sigma"]).astype(int),
                   qlike=ret ** 2 / f["sigma"] ** 2 - np.log(ret ** 2 / f["sigma"] ** 2 + 1e-12) - 1)
    ledger.append_outcomes(con, out, now=evening(end_date))


WEEK1 = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
WEEK2 = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]           # Dec 25 is a holiday


@pytest.fixture
def lpath(tmp_path):
    p = tmp_path / "ledger.sqlite"
    with ledger.connect(p) as con:
        for i, d in enumerate(WEEK1):
            log_day(con, d, 1.0 + 0.02 * i, seed=i)
    return p


def test_week_dates():
    assert recap.week_end("2026-12-14") == "2026-12-18"
    assert recap.week_end("2026-12-18") == "2026-12-18"
    assert recap.week_end("2026-12-20") == "2026-12-18"        # Sunday belongs to the week before
    assert recap.week_start("2026-12-18") == "2026-12-14"


def test_written_on_friday_once_and_frozen(lpath):
    with ledger.connect(lpath) as con:
        # Thursday evening: not due yet, the Friday run has not happened
        fc = ledger.read_forecasts(con)
        assert recap.due(fc[fc["as_of"] <= "2026-12-17"], set(), evening("2026-12-17")) == []
        assert recap.publish_due(con, now=evening("2026-12-18")) == ["2026-12-18"]
        assert recap.publish_due(con, now=evening("2026-12-18")) == []           # once only
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute("UPDATE recaps SET payload = '{}'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            con.execute("DELETE FROM recaps")
        [r] = recap.read_all(con)
        assert r["verified"] and r["week_end"] == "2026-12-18" and r["as_of"] == "2026-12-18"
        # the ledger's own integrity check is unaffected by the extra table
        assert ledger.verify_chain(con)[0]


def test_holiday_friday_waits_for_next_open(lpath):
    with ledger.connect(lpath) as con:
        recap.publish_due(con, now=evening("2026-12-18"))
        for i, d in enumerate(WEEK2):
            log_day(con, d, 1.5, seed=10 + i)
        assert recap.publish_due(con, now=evening("2026-12-25")) == []           # no Friday run
        assert recap.publish_due(con, now=utc(2026, 12, 28, 14, 31)) == ["2026-12-25"]   # after Monday 9:30 ET
        r = recap.read_all(con)[0]
        assert r["week_end"] == "2026-12-25" and r["as_of"] == "2026-12-24"
        assert r["prev_as_of"] == "2026-12-18" and r["ref"] == "a week earlier"
        assert r["market"]["direction"] == "higher"      # scale went from ~1.08 to 1.5


def test_depends_only_on_data_up_to_friday(lpath):
    with ledger.connect(lpath) as con:
        score_window(con, "2026-12-14", "2026-12-18", seed=1)
        recap.publish_due(con, now=evening("2026-12-18"))
        stored = recap.read_all(con)[0]
        # a week later: more runs, and outcomes for windows ending after the Friday
        for i, d in enumerate(WEEK2):
            log_day(con, d, 0.8, seed=20 + i)
        score_window(con, "2026-12-15", "2026-12-21", seed=2)
        again = recap.canonical(recap.finalize(recap.build(ledger.read_forecasts(con), "2026-12-18")))
    with ledger.connect(lpath) as con:
        text = con.execute("SELECT payload FROM recaps WHERE week_end = '2026-12-18'").fetchone()[0]
    assert again == text
    s = stored["scored"][0]
    assert s["n"] == len(TICKERS) and s["inside"] + s["outside"] == s["n"]
    assert "coverage_garch" in s and "error_vs_garch" in s


def test_first_week_compares_with_first_run(lpath):
    with ledger.connect(lpath) as con:
        r = recap.build(ledger.read_forecasts(con), "2026-12-18")
    assert r["prev_as_of"] == "2026-12-14" and r["ref_short"] == "the first run"
    assert r["breadth"]["n"] == len(TICKERS)
    assert [f["ticker"] for f in r["sectors"]] and all(f["change"] is not None for f in r["sectors"])
    changes = [f["change"] for f in r["sectors"]]
    assert changes == sorted(changes, reverse=True)


def test_late_runs_are_ignored(tmp_path):
    p = tmp_path / "l.sqlite"
    with ledger.connect(p) as con:
        rows = pd.DataFrame([dict(as_of="2026-12-18", ticker="SPY", horizon=5, model=m, sigma=0.02, mult90=1.7)
                             for m in live.MODELS])
        ledger.append_run(con, rows, method_version="1", data_source="t", code_version="t",
                          now=utc(2026, 12, 21, 15, 0))       # after Monday's open: late
        assert recap.publish_due(con, now=utc(2026, 12, 21, 23, 0)) == []


BANNED = [r"\byou\b", r"\byour\b", r"\bshould\b", r"\bbuy\b", r"\bsell\b", r"\brebalanc", r"\ballocat",
          r"will (rise|fall|go up|go down|drop|climb|crash|rally)", r"\boutperform", r"\bprofit", r"\bbullish",
          r"\bbearish", r"\bguarantee", r"\bpredicts?\b"]


def _main_text(html: str) -> str:
    main = html.split('<main id="content">', 1)[1].split("</main>", 1)[0]
    return re.sub(r"<[^>]+>", " ", main)


def test_site_pages_feed_and_wording(lpath, tmp_path, monkeypatch):
    with ledger.connect(lpath) as con:
        score_window(con, "2026-12-14", "2026-12-18", seed=3)
        recap.publish_due(con, now=evening("2026-12-18"))
        for i, d in enumerate(WEEK2):
            log_day(con, d, 0.9, seed=30 + i)
        recap.publish_due(con, now=utc(2026, 12, 28, 23, 0))
        recaps = recap.read_all(con)
    assert [r["week_end"] for r in recaps] == ["2026-12-25", "2026-12-18"]
    monkeypatch.setattr(site.scorecard, "load_backtest", lambda path=None: {})
    out = site.build(tmp_path / "site", ledger_path=lpath, now=utc(2026, 12, 28, 23, 30))

    titles = set()
    for r in recaps:
        html = (out / "recap" / r["week_end"] / "index.html").read_text()
        title = re.search(r"<title>(.*?)</title>", html).group(1)
        titles.add(title)
        assert r["week_end"][:4] in title or "December" in title
        assert f'<link rel="canonical" href="{site.config.SITE_URL}/recap/{r["week_end"]}/">' in html
        assert re.search(r'<meta name="description" content="[^"]{60,}">', html)
        assert "noindex" not in html
        assert "Statistical estimates, not advice." in html                    # disclaimer in footer
        assert "How to read this" in html and r["sha256"] in html
        body = _main_text(html).lower()
        for pat in BANNED:
            assert not re.search(pat, body), f"advice-like wording {pat!r} on recap {r['week_end']}"
    assert len(titles) == len(recaps)
    # every stored sentence passes the same check
    for r in recaps:
        words = " ".join(r["summary"] + [r["title"], r["description"]]
                         + [t for s in r["scored"] for t in s["text"]]).lower()
        for pat in BANNED:
            assert not re.search(pat, words), pat

    index = (out / "recap" / "index.html").read_text()
    assert "/recap/2026-12-18/" in index and "/recap/2026-12-25/" in index
    sitemap = (out / "sitemap.xml").read_text()
    for path in ("/recap/", "/recap/2026-12-18/", "/recap/2026-12-25/"):
        assert f"{site.config.SITE_URL}{path}</loc>" in sitemap
    feed = ET.parse(out / "recap" / "feed.xml").getroot()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = feed.findall("a:entry", ns)
    assert len(entries) == 2
    assert entries[0].find("a:id", ns).text.endswith("/recap/2026-12-25/")
    # the newer page links back to the older one and vice versa
    assert 'href="/recap/2026-12-18/"' in (out / "recap" / "2026-12-25" / "index.html").read_text()
    assert 'href="/recap/2026-12-25/"' in (out / "recap" / "2026-12-18" / "index.html").read_text()


def test_empty_ledger_builds_index(tmp_path, monkeypatch):
    monkeypatch.setattr(site.scorecard, "load_backtest", lambda path=None: {})
    out = site.build(tmp_path / "site", ledger_path=tmp_path / "empty.sqlite", now=utc(2026, 12, 18, 23))
    assert "first recap will appear" in (out / "recap" / "index.html").read_text()
    ET.parse(out / "recap" / "feed.xml")
