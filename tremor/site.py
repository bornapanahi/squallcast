"""Build the public scorecard as static, server-rendered HTML (Jinja templates).

    python -m tremor.site            # writes the pages to site_build/

Why static HTML: search engines read it directly, it loads fast, it can be served
from any web host or CDN, and there is no server to keep running. Every page has
a clean URL (/scorecard/methodology/), its own title and description, and a
canonical link. Raw data is published as CSV so anyone can check our numbers.
"""
from __future__ import annotations

import logging
import math
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import config, ledger, live, recap, scorecard, seo, tickerpages, waitlist

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "templates"
STATIC = HERE / "static"
log = logging.getLogger("tremor.site")
# Public pages the server draws itself (tremor/webapp/views.py) that belong in the sitemap.
SERVER_PAGES = ["/market/", "/methodology/portfolio-risk/"]
PRIVACY_UPDATED = "2026-12-15"     # change this whenever privacy.html changes


# ------------------------------------------------------------------ formatting


def _ok(x) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def f_pct(x, digits=1, signed=False):
    if not _ok(x):
        return "n/a"
    s = f"{x:+.{digits}f}%" if signed else f"{x:.{digits}f}%"
    return s.replace("-", "−")


def f_num(x, digits=3):
    return f"{x:.{digits}f}" if _ok(x) else "n/a"


def f_int(x):
    return f"{int(x):,}" if _ok(x) else "n/a"


def f_date(s):
    if not s:
        return "n/a"
    d = pd.Timestamp(s)
    return f"{d:%b} {d.day}, {d.year}"


def f_ts(s):
    if not s:
        return "n/a"
    d = pd.Timestamp(s)
    return f"{d:%b} {d.day}, {d.year} at {d:%H:%M} UTC"


def make_env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "xml"]),
                      trim_blocks=True, lstrip_blocks=True)
    env.filters.update(pct=f_pct, num=f_num, int=f_int, date=f_date, ts=f_ts)
    env.globals.update(site_name=config.SITE_NAME, site_url=config.SITE_URL,
                       horizon_labels=scorecard.HORIZON_LABELS, horizon_short=scorecard.HORIZON_SHORT,
                       founder_name=config.FOUNDER_NAME, contact_email=config.CONTACT_EMAIL,
                       consent_text=waitlist.consent_text(), pending_days=waitlist.PENDING_DAYS,
                       privacy_updated=PRIVACY_UPDATED, crumbs_items=crumbs_items,
                       verification_tags=seo.verification_tags)
    return env


def crumbs_items(crumbs) -> list[dict]:
    """schema.org BreadcrumbList items from [(label, path), ...]."""
    return [{"@type": "ListItem", "position": i + 1, "name": label, "item": config.SITE_URL + href}
            for i, (label, href) in enumerate(crumbs)]


# ------------------------------------------------------------------ data


def ticker_names() -> dict:
    """Company names from the price database, if it exists (optional)."""
    try:
        con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        try:
            return dict(con.execute("SELECT ticker, COALESCE(name, '') FROM tickers").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def missed_days(runs: pd.DataFrame) -> list[str]:
    """Trading days since tracking began that have no run at all. Skipping a day
    after seeing bad news would flatter the record, so gaps are shown publicly."""
    if runs.empty:
        return []
    try:
        con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        try:
            days = [d for (d,) in con.execute(
                "SELECT date FROM prices WHERE ticker = 'SPY' AND date >= ? AND date <= ? ORDER BY date",
                (runs["as_of"].min(), runs["as_of"].max()))]
        finally:
            con.close()
    except sqlite3.Error:
        return []
    have = set(runs["as_of"])
    return [d for d in days if d not in have]


# Columns published in /scorecard/data/forecasts.csv. This is an allowlist on purpose: realised
# returns and variances are close to raw price data, which our free data source does not let us
# redistribute, so they stay in the private ledger. QLIKE is left out too, because together with
# sigma it gives back the realised variance. inside90 (did the move land inside the range: 1 or 0)
# is kept so anyone can recount the published coverage figures.
PUBLIC_FORECAST_COLUMNS = ["as_of", "ticker", "horizon", "model", "sigma", "mult90", "run_id", "created_at",
                           "on_time", "method_version", "end_date", "status", "inside90", "scored_at"]


def public_forecasts(df: pd.DataFrame) -> pd.DataFrame:
    """The ledger's forecasts trimmed to the columns that are safe to publish."""
    return df.sort_values(["as_of", "horizon", "model", "ticker"])[PUBLIC_FORECAST_COLUMNS]


def day_rows(df: pd.DataFrame, as_of: str, names: dict) -> list[dict]:
    d = df[(df["as_of"] == as_of) & (df["model"] == live.HEADLINE)]
    out = {}
    for r in d.itertuples(index=False):
        row = out.setdefault(r.ticker, {"ticker": r.ticker, "name": names.get(r.ticker, "")})
        lo, hi = scorecard.pct_range(r.sigma, r.mult90)
        cell = dict(lo=lo, hi=hi, status=r.status)
        if r.status == "scored":                 # hit or miss only: the realised move itself stays private
            cell["inside"] = bool(r.inside90)
        row[int(r.horizon)] = cell
    return [out[k] for k in sorted(out)]


# ------------------------------------------------------------------ build


class Page:
    def __init__(self, path: str, title: str, description: str, template: str, index: bool = True,
                 lastmod: str | None = None, **ctx):
        self.path, self.title, self.description = path, title, description
        self.template, self.index, self.ctx = template, index, ctx
        self.lastmod = lastmod          # date the page's data last changed (for the sitemap)

    @property
    def url(self):
        return config.SITE_URL + self.path


def _write(out: Path, url_path: str, html: str) -> None:
    target = out / url_path.strip("/") / "index.html" if url_path != "/" else out / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")


def build(out: Path | None = None, ledger_path: Path | None = None, now: datetime | None = None) -> Path:
    out = Path(out or config.SITE_DIR)
    now = now or datetime.now(timezone.utc)
    with ledger.connect(ledger_path) as con:
        all_fc = ledger.read_forecasts(con, on_time_only=False)
        runs = ledger.read_runs(con)
        notes = ledger.read_notes(con)
        chain_ok, chain_msg = ledger.verify_chain(con)
        recaps = recap.read_all(con)
    on_time = all_fc[all_fc["on_time"] == 1]
    current = on_time[on_time["method_version"] == live.METHOD_VERSION]
    horizons = [scorecard.score_horizon(current, h) for h in config.HORIZONS]
    backtest = scorecard.load_backtest()
    snapshot = scorecard.latest_snapshot(current)
    names = ticker_names()
    n_late = int((runs["on_time"] == 0).sum()) if len(runs) else 0
    started = runs["as_of"].min() if len(runs) else None
    common = dict(updated=ledger.iso(now), runs=runs, notes=notes, chain_ok=chain_ok, chain_msg=chain_msg,
                  started=started, n_late=n_late, missed=missed_days(runs), method_version=live.METHOD_VERSION,
                  data_source=runs["data_source"].iloc[-1] if len(runs) else config.PRICE_SOURCE,
                  models=scorecard.MODEL_LABELS, headline=live.HEADLINE)

    pages = [
        Page("/", f"{config.SITE_NAME}: how risky is your portfolio right now?",
             "See how much your stocks and funds could swing next week and next month, in plain English, "
             "with a public scorecard. Risk estimates, not stock picks.",
             "home.html"),
        Page("/about/", f"About {config.SITE_NAME}: who builds it and how it works",
             f"Why {config.SITE_NAME} exists, who is building it, how its volatility models are tested, "
             "and what it does not do.",
             "about.html"),
        Page("/privacy/", f"Privacy policy | {config.SITE_NAME}",
             "What we collect when you join the waitlist (only your email and consent record), "
             "what we use it for, and how to delete it with one click.",
             "privacy.html"),
        Page("/scorecard/", f"Volatility forecast scorecard: live, timestamped results | {config.SITE_NAME}",
             "Every forecast we publish is logged before the market opens and scored after the fact. "
             "See how often real price swings landed inside our 90% ranges, compared with standard baselines.",
             "scorecard.html", horizons=horizons, snapshot=snapshot, backtest=backtest),
        Page("/scorecard/methodology/", f"How the scorecard works | {config.SITE_NAME}",
             "How we log volatility forecasts before the market opens, score them once the outcome is known, "
             "and why every result, good or bad, stays public.",
             "methodology.html"),
        Page("/scorecard/backtest/", f"Backtest results, 2008 to 2026 | {config.SITE_NAME}",
             "How our volatility forecasts would have done on 19 years of past data, including the years "
             "and asset types where they did badly.",
             "backtest.html", backtest=backtest),
        Page("/scorecard/log/", f"Forecast log: every daily run with its timestamp | {config.SITE_NAME}",
             "The full list of daily forecast runs, when each was written, the deadline it had to beat, "
             "and a hash that makes later edits detectable.",
             "log.html"),
    ]
    tpages, ticker_paths = ticker_pages(current)
    pages += tpages
    for r in runs.itertuples(index=False):
        rows = day_rows(all_fc, r.as_of, names)
        pages.append(Page(f"/scorecard/log/{r.as_of}/",
                          f"Forecasts made at the close of {f_date(r.as_of)} | {config.SITE_NAME}",
                          f"The {len(rows)} volatility forecasts logged after the market close on "
                          f"{f_date(r.as_of)}, with their 90% ranges and, once known, the real outcome.",
                          "day.html", index=False, run=r, rows=rows, ticker_paths=ticker_paths))

    pages += recap.pages(recaps, Page)

    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    env = make_env()
    for p in pages:
        html = env.get_template(p.template).render(page=p, **common, **p.ctx)
        _write(out, p.path, html)
    shutil.copytree(STATIC, out / "static")
    data = out / "scorecard" / "data"
    data.mkdir(parents=True, exist_ok=True)
    public_forecasts(all_fc).to_csv(data / "forecasts.csv", index=False)
    runs.to_csv(data / "runs.csv", index=False)
    recap.write_feed(out, env, recaps, now)
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {config.SITE_URL}/sitemap.xml\n")
    listed = [p for p in pages if p.index] + [Page(path, "", "", "") for path in SERVER_PAGES]
    (out / "sitemap.xml").write_text(env.get_template("sitemap.xml").render(
        pages=listed, lastmod=now.strftime("%Y-%m-%d")))
    if seo.is_placeholder():
        log.warning("TREMOR_SITE_URL is not set: links in these pages point at %s, so search engines "
                    "can't use them. Set it before the site goes live.", config.SITE_URL)
    return out


def ticker_pages(current: pd.DataFrame) -> tuple[list[Page], dict]:
    """One risk page per published stock or ETF, plus the two hub pages (/risk/ and /etf/).
    Pages without enough forecast history are built but marked noindex (see tickerpages.py).
    Returns the pages and {ticker: url path} for linking from other pages."""
    built, data = tickerpages.build_pages(current, corr_model=tickerpages.correlations())
    if not built:
        return [], {}
    out = []
    for tp in built:
        crumbs = [("Home", "/"), ("Stocks" if tp.kind == "stock" else "ETFs", "/risk/" if tp.kind == "stock" else "/etf/"),
                  (tp.ctx["group_label"], ("/risk/" if tp.kind == "stock" else "/etf/") + "#" + tp.ctx["group_anchor"]),
                  (tp.ticker, tp.path)]
        out.append(Page(tp.path, tickerpages.page_title(tp, config.SITE_NAME), tickerpages.page_description(tp),
                        "ticker.html", index=tp.indexable, lastmod=tp.snap.as_of, t=tp, crumbs=crumbs,
                        all_pages=data["pages"], index_min_days=tickerpages.INDEX_MIN_DAYS,
                        levels=risk_levels()))
    as_of = data["as_of"]
    for kind, path, title, desc in (
            ("stock", "/risk/", f"Stock risk levels by sector: S&P 500 volatility forecasts | {config.SITE_NAME}",
             f"Estimated one-week and one-month swings for S&P 500 stocks, sector by sector, as of "
             f"{tickerpages.date_words(as_of)}. Every forecast is logged before the market opens and scored later."),
            ("etf", "/etf/", f"ETF risk levels: volatility forecasts for major funds | {config.SITE_NAME}",
             f"Estimated one-week and one-month swings for major stock, bond and commodity ETFs, as of "
             f"{tickerpages.date_words(as_of)}. Statistical estimates of the size of moves, not their direction.")):
        groups = data["hubs"][kind]
        has_index = any(p.index for p in out if p.path.startswith(path))
        out.append(Page(path, title, desc, "ticker_hub.html", index=has_index, lastmod=as_of, kind=kind,
                        groups=groups, hub_as_of=as_of, n_total=data["n_stocks" if kind == "stock" else "n_etfs"],
                        index_min_days=tickerpages.INDEX_MIN_DAYS,
                        crumbs=[("Home", "/"), ("Stocks" if kind == "stock" else "ETFs", path)]))
    return out, {tp.ticker: tp.path for tp in built}


def risk_levels() -> list[dict]:
    """The six levels with the yearly volatility each covers, for the 'what this level means' table."""
    from .webapp import risk
    rows, lo = [], 0.0
    for bound, label in risk.LEVELS:
        rows.append(dict(label=label, lo=lo * 100, hi=None if bound == math.inf else bound * 100,
                         meaning=tickerpages.LEVEL_MEANING[label]))
        lo = bound
    return rows


if __name__ == "__main__":
    print(build())
