"""Tests for the public per-ticker risk pages (/risk/aapl/, /etf/spy/) and their hubs.

The promises being tested:
- only tickers in an enabled rollout wave get a page;
- a page stays noindex, and out of the sitemap, until its ticker has enough forecast history;
- every page has its own title, description and canonical URL, honest structured data,
  internal links, and the disclaimer;
- the text is built from each ticker's own numbers and never gives advice or a direction;
- the pages need only the ledger (no price database) and show no price levels.
"""
import json
import math
import re
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from tremor import config, db, ledger, site, tickerpages

MODELS = ["naive", "garch", "har", "lgbm", "blend"]
STOCKS = {"AAPL": ("Apple Inc.", "Information Technology", 0.012),
          "MSFT": ("Microsoft", "Information Technology", 0.011),
          "NVDA": ("Nvidia", "Information Technology", 0.030),
          "ZZZZ": ("Unpublished Example Co.", "Information Technology", 0.020),   # in no wave
          "JPM": ("JPMorgan Chase", "Financials", 0.014)}
ETFS = {"SPY": 0.009, "QQQ": 0.012, "XLK": 0.013, "TLT": 0.007}
BANNED = ("you should", "we recommend", "buy now", "sell now", "will rise", "will fall", "will go up",
          "will go down", "guaranteed", "we predict the market", "time to buy", "time to sell")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "prices.sqlite")
    monkeypatch.setattr(config, "LEDGER_PATH", tmp_path / "ledger.sqlite")
    monkeypatch.setattr(config, "SITE_DIR", tmp_path / "site")
    monkeypatch.setattr(config, "SITE_URL", "https://tremor.test")
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(tmp_path / "no-riskmodel.npz"))
    monkeypatch.delenv("TREMOR_TICKER_WAVES", raising=False)
    return tmp_path


def write_meta():
    with db.connect() as con:
        con.executemany("INSERT OR REPLACE INTO tickers VALUES (?,?,?,?)",
                        [(t, "stock", n, s) for t, (n, s, _) in STOCKS.items()]
                        + [(t, "etf", None, None) for t in ETFS])


def fill_ledger(n_days: int, seed: int = 1, short: dict | None = None):
    """n_days daily runs with every model and both horizons, then outcomes for every
    window that has ended. `short` maps a ticker to how many of the LAST days it appears in."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2026-09-01", periods=n_days)
    base = {t: v[2] for t, v in STOCKS.items()} | ETFS
    short = short or {}
    with ledger.connect() as con:
        for i, d in enumerate(days):
            rows = []
            for t, s in base.items():
                if t in short and i < n_days - short[t]:
                    continue
                daily = s * (1 + 0.25 * math.sin(i / 7 + len(t)))
                for h in (5, 21):
                    for k, m in enumerate(MODELS):
                        rows.append(dict(as_of=f"{d:%Y-%m-%d}", ticker=t, horizon=h, model=m,
                                         sigma=daily * math.sqrt(h) * (1 + 0.05 * k), mult90=1.6))
            ledger.append_run(con, pd.DataFrame(rows), method_version="1", data_source="test", code_version="t",
                              now=datetime(d.year, d.month, d.day, 23, tzinfo=timezone.utc))
        f = ledger.read_forecasts(con)
        out = []
        for r in f.itertuples(index=False):
            end_i = days.get_loc(pd.Timestamp(r.as_of)) + r.horizon
            if end_i >= n_days:
                continue
            ret = float(rng.normal(0, r.sigma))
            out.append(dict(as_of=r.as_of, ticker=r.ticker, horizon=r.horizon, model=r.model,
                            end_date=f"{days[end_i]:%Y-%m-%d}", status="scored", realized_var=r.sigma ** 2,
                            realized_ret=ret, inside90=int(abs(ret) <= r.mult90 * r.sigma),
                            qlike=float(np.log(r.sigma ** 2) + ret ** 2 / r.sigma ** 2)))
        ledger.append_outcomes(con, pd.DataFrame(out))
    return days


def read(root, path):
    return (root / path.strip("/") / "index.html").read_text()


def test_pages_rollout_noindex_and_sitemap(env, monkeypatch):
    write_meta()
    monkeypatch.setattr(tickerpages, "INDEX_MIN_DAYS", 20)
    days = fill_ledger(30, short={"MSFT": 3})          # MSFT joined only 3 days ago
    root = site.build()

    # only wave tickers get a page; stocks under /risk/, funds under /etf/
    for p in ("/risk/aapl/", "/risk/msft/", "/risk/nvda/", "/risk/jpm/", "/etf/spy/", "/etf/qqq/",
              "/etf/xlk/", "/etf/tlt/", "/risk/", "/etf/"):
        assert (root / p.strip("/") / "index.html").exists(), p
    assert not (root / "risk" / "zzzz").exists()
    assert not (root / "etf" / "aapl").exists() and not (root / "risk" / "spy").exists()

    aapl, msft = read(root, "/risk/aapl/"), read(root, "/risk/msft/")
    assert "noindex" not in aapl                         # 30 days of history
    assert '<meta name="robots" content="noindex, follow">' in msft     # only 3 days
    sm = (root / "sitemap.xml").read_text()
    last = f"{days[-1]:%Y-%m-%d}"
    assert f"<loc>https://tremor.test/risk/aapl/</loc><lastmod>{last}</lastmod>" in sm
    assert "/risk/msft/" not in sm and "/risk/zzzz/" not in sm
    assert "https://tremor.test/risk/</loc>" in sm and "https://tremor.test/etf/</loc>" in sm

    # the unpublished ticker still counts among its sector's peers, but is never linked
    assert "Of the 4 Information Technology stocks in the S&amp;P 500 we forecast" in aapl
    assert "/risk/zzzz/" not in aapl and "/risk/zzzz/" not in read(root, "/risk/")
    # the daily log links to published pages
    assert '<a href="/risk/aapl/">AAPL</a>' in read(root, f"/scorecard/log/{last}/")


def test_new_tickers_and_hubs_wait_for_history(env, monkeypatch):
    write_meta()
    fill_ledger(3)
    root = site.build()
    for p in ("/risk/aapl/", "/etf/spy/", "/risk/", "/etf/"):
        assert "noindex" in read(root, p), p
    sm = (root / "sitemap.xml").read_text()
    assert "/risk/" not in sm and "/etf/" not in sm
    assert "/scorecard/methodology/" in sm


def test_seo_basics_and_structured_data(env, monkeypatch):
    write_meta()
    monkeypatch.setattr(tickerpages, "INDEX_MIN_DAYS", 5)
    fill_ledger(30)
    root = site.build()
    paths = ["/risk/aapl/", "/risk/msft/", "/risk/nvda/", "/risk/jpm/", "/etf/spy/", "/etf/qqq/", "/etf/xlk/",
             "/etf/tlt/", "/risk/", "/etf/"]
    titles, descs = set(), set()
    for p in paths:
        html = read(root, p)
        titles.add(re.search(r"<title>(.+?)</title>", html).group(1))
        d = re.search(r'<meta name="description" content="(.+?)">', html).group(1)
        assert 80 <= len(d) <= 230, (p, len(d))
        descs.add(d)
        assert f'<link rel="canonical" href="https://tremor.test{p}">' in html
        assert "not investment advice" in html
        assert p == p.lower()
        blocks = re.findall(r'<script type="application/ld\+json">\s*(.+?)\s*</script>', html, re.S)
        assert blocks, p
        types = [json.loads(b)["@type"] for b in blocks]
        assert "BreadcrumbList" in types
        # no rating, review or product markup: nothing here is a review or a product
        assert not {"Review", "AggregateRating", "Product", "FinancialProduct"} & set(types)
        crumbs = json.loads(blocks[types.index("BreadcrumbList")])["itemListElement"]
        assert crumbs[-1]["item"] == f"https://tremor.test{p}"
        low = re.sub(r"<[^>]+>", " ", html).lower()
        for b in BANNED:
            assert b not in low, (b, p)
    assert len(titles) == len(paths) and len(descs) == len(paths)

    aapl = read(root, "/risk/aapl/")
    for link in ("/scorecard/", "/scorecard/methodology/", "/risk/#information-technology", "/etf/xlk/",
                 "/etf/spy/", "/risk/msft/"):
        assert f'href="{link}"' in aapl, link
    assert "Apple Inc. (AAPL) risk forecast" in aapl
    xlk = read(root, "/etf/xlk/")
    assert 'href="/risk/aapl/"' in xlk                  # a sector fund links to its sector's stocks
    hub = read(root, "/risk/")
    assert 'id="information-technology"' in hub and 'id="financials"' in hub


def test_history_chart_and_track_record(env, monkeypatch):
    write_meta()
    fill_ledger(40)
    root = site.build()
    aapl = read(root, "/risk/aapl/")
    assert '<svg class="hist"' in aapl
    assert aapl.count('class="band"') >= 40
    assert 'class="hit"' in aapl                         # finished weeks show the real move
    assert "are still waiting for their week to end" in aapl
    assert "Too early to judge" in aapl                  # 35 scored days < 100 needed for a verdict
    assert "GARCH(1,1)" in aapl and "Naive" in aapl      # compared with the baselines


def test_first_day_page_is_honest_about_having_no_history(env):
    write_meta()
    fill_ledger(1)
    root = site.build()
    aapl = read(root, "/risk/aapl/")
    assert '<svg class="hist"' not in aapl
    assert "first daily forecast logged for AAPL" in aapl
    assert "No 1-week forecasts have been scored yet" in aapl
    assert "noindex" in aapl


def test_text_is_built_from_each_tickers_own_numbers(env):
    write_meta()
    fill_ledger(30)
    root = site.build()

    def body(p):
        html = read(root, p)
        main = html.split('<main id="content">')[1].split("</main>")[0]
        return set(re.findall(r"<p>(.+?)</p>", re.sub(r"\s+", " ", main)))
    a, n, t = body("/risk/aapl/"), body("/risk/nvda/"), body("/etf/tlt/")
    # most paragraphs differ between pages; only the fixed explanations repeat
    assert len(a & n) / len(a | n) < 0.5
    assert len(a & t) / len(a | t) < 0.5
    assert "times that of the S&amp;P 500 fund SPY" in read(root, "/risk/nvda/")


def test_waves_control_which_pages_exist(env, monkeypatch):
    write_meta()
    fill_ledger(2)
    monkeypatch.setenv("TREMOR_TICKER_WAVES", "0")
    root = site.build()
    assert not (root / "risk").exists() and not (root / "etf").exists()
    assert tickerpages.published_tickers(1)[:3] == ["SPY", "QQQ", "VOO"]
    assert len(tickerpages.WAVES[0]) == 50 and len(set(tickerpages.WAVES[0])) == 50


def test_pages_show_no_price_levels(env):
    """Pages show derived forecasts and percentage moves, never prices (licence caveat)."""
    write_meta()
    fill_ledger(30)
    root = site.build()
    html = read(root, "/risk/aapl/")
    main = html.split('<main id="content">')[1].split("</main>")[0]
    text = re.sub(r"<[^>]+>", " ", main)
    # the only dollar amounts are the worked example on a $10,000 holding
    amounts = re.findall(r"\$[\d,]+", text)
    assert amounts and all(a in ("$10,000",) or int(a[1:].replace(",", "")) < 10_000 for a in amounts)
    assert "close price" not in text.lower() and "closing price" not in text.lower()


def test_plain_english_guardrails():
    s = tickerpages.Snap("ABC", "2026-12-14", 0.08, 0.2, 1.6, 1.6)
    snaps = {"ABC": s, "SPY": tickerpages.Snap("SPY", "2026-12-14", 0.02, 0.04, 1.6, 1.6)}
    for models in ({"naive": 0.04, "garch": 0.05, "har": 0.08, "lgbm": 0.12},
                   {"naive": 0.2, "garch": 0.08, "har": 0.08, "lgbm": 0.081}, {}):
        text = " ".join(tickerpages.plain_english("ABC", s, snaps, models, {"n_runs": 1}, "stock")).lower()
        assert "4.0 times" in text
        for b in BANNED:
            assert b not in text
    assert "disagree" in " ".join(tickerpages.plain_english(
        "ABC", s, snaps, {"garch": 0.05, "har": 0.08, "lgbm": 0.12}, {}, "stock"))
    assert tickerpages.lede("ABC", "", s).endswith("not which way.")
