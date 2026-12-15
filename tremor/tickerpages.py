"""Public risk pages for single stocks and ETFs: /risk/aapl/, /etf/spy/ and the two hub pages.

Each page shows numbers that exist nowhere else: the latest logged forecast for that
ticker, how its past forecasts scored against what really happened, how it compares
with its peers, and which tickers it has moved with. The sentences are built from those
numbers, so two pages only read alike when their data is alike.

Two safeguards keep this from looking like mass-produced pages to search engines:

1. Rollout in waves. Only tickers in an enabled wave get a page (WAVES below,
   TREMOR_TICKER_WAVES sets how many waves are on). Wave 1 is about 50 of the most
   searched names; later waves add about 100 each, once Search Console shows the
   earlier pages being indexed. `python -m tremor.tickerpages next-wave` suggests the
   next batch.
2. No index without history. A page is marked noindex, and left out of the sitemap,
   until its ticker has INDEX_MIN_DAYS on-time daily forecasts under the current method.
   Visitors can still open it; search engines are asked to wait.

Data licence note: the pages show forecasts and scores derived from prices, never price
levels or price series. The one exception is the real move over each finished forecast
window (a percentage), which the scorecard already publishes; see the PR notes.
"""
from __future__ import annotations

import math
import os
import sqlite3
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import config, live, scorecard
from .webapp import risk

# ------------------------------------------------------------------ rollout

# A ticker's page is indexable once it has this many on-time daily forecasts (about 4 weeks).
# By then about 15 of its one-week forecasts have been scored, enough to draw the chart.
INDEX_MIN_DAYS = int(os.environ.get("TREMOR_TICKER_INDEX_MIN_DAYS", "20"))

WAVES: list[list[str]] = [
    # Wave 1: widely held funds and the most searched stocks, across all sectors.
    ["SPY", "QQQ", "VOO", "VTI", "IWM", "DIA", "SCHD", "SMH", "ARKK", "TLT", "GLD", "VUG", "VIG",
     "XLK", "XLF", "XLE", "BND", "VNQ",
     "AAPL", "NVDA", "TSLA", "MSFT", "AMZN", "GOOGL", "META", "AMD", "NFLX", "JPM", "BRK-B", "AVGO",
     "PLTR", "COST", "KO", "DIS", "INTC", "BA", "V", "WMT", "XOM", "PFE", "JNJ", "UNH", "LLY",
     "ORCL", "CRM", "MU", "COIN", "HOOD", "SMCI", "PG"],
]


def enabled_waves() -> int:
    return max(0, int(os.environ.get("TREMOR_TICKER_WAVES", "1")))


def published_tickers(waves: int | None = None) -> list[str]:
    n = enabled_waves() if waves is None else waves
    out: list[str] = []
    for w in WAVES[:n]:
        out += [t for t in w if t not in out]
    return out


# ------------------------------------------------------------------ fund facts
# Fund names and our own grouping. Written here, not copied from fund sponsors' pages.

ETF_INFO = {
    "SPY": ("SPDR S&P 500 ETF Trust", "us"), "VOO": ("Vanguard S&P 500 ETF", "us"),
    "VTI": ("Vanguard Total Stock Market ETF", "us"), "DIA": ("SPDR Dow Jones Industrial Average ETF", "us"),
    "IWM": ("iShares Russell 2000 ETF", "us"), "QQQ": ("Invesco QQQ Trust (Nasdaq-100)", "us"),
    "SCHD": ("Schwab U.S. Dividend Equity ETF", "style"), "VIG": ("Vanguard Dividend Appreciation ETF", "style"),
    "VUG": ("Vanguard Growth ETF", "style"), "VTV": ("Vanguard Value ETF", "style"),
    "ARKK": ("ARK Innovation ETF", "style"),
    "XLK": ("Technology Select Sector SPDR Fund", "sector"), "XLF": ("Financial Select Sector SPDR Fund", "sector"),
    "XLE": ("Energy Select Sector SPDR Fund", "sector"), "XLV": ("Health Care Select Sector SPDR Fund", "sector"),
    "XLY": ("Consumer Discretionary Select Sector SPDR Fund", "sector"),
    "XLP": ("Consumer Staples Select Sector SPDR Fund", "sector"),
    "XLI": ("Industrial Select Sector SPDR Fund", "sector"), "XLU": ("Utilities Select Sector SPDR Fund", "sector"),
    "XLB": ("Materials Select Sector SPDR Fund", "sector"), "XLRE": ("Real Estate Select Sector SPDR Fund", "sector"),
    "XLC": ("Communication Services Select Sector SPDR Fund", "sector"),
    "SMH": ("VanEck Semiconductor ETF", "sector"), "VNQ": ("Vanguard Real Estate ETF", "sector"),
    "VEA": ("Vanguard FTSE Developed Markets ETF", "intl"), "EFA": ("iShares MSCI EAFE ETF", "intl"),
    "VWO": ("Vanguard FTSE Emerging Markets ETF", "intl"), "EEM": ("iShares MSCI Emerging Markets ETF", "intl"),
    "TLT": ("iShares 20+ Year Treasury Bond ETF", "bonds"), "IEF": ("iShares 7-10 Year Treasury Bond ETF", "bonds"),
    "SHY": ("iShares 1-3 Year Treasury Bond ETF", "bonds"), "AGG": ("iShares Core U.S. Aggregate Bond ETF", "bonds"),
    "BND": ("Vanguard Total Bond Market ETF", "bonds"), "TIP": ("iShares TIPS Bond ETF", "bonds"),
    "LQD": ("iShares iBoxx $ Investment Grade Corporate Bond ETF", "bonds"),
    "HYG": ("iShares iBoxx $ High Yield Corporate Bond ETF", "bonds"),
    "GLD": ("SPDR Gold Shares", "commod"), "SLV": ("iShares Silver Trust", "commod"),
    "USO": ("United States Oil Fund", "commod"),
}
ETF_GROUPS = {"us": "Broad US stock market", "style": "US stock styles and themes", "sector": "US sectors and industries",
              "intl": "Stocks outside the US", "bonds": "Bonds", "commod": "Gold, silver and oil"}
# The sector fund that holds each S&P 500 sector (GICS sector names, as the index uses them).
SECTOR_ETF = {"Information Technology": "XLK", "Financials": "XLF", "Energy": "XLE", "Health Care": "XLV",
              "Consumer Discretionary": "XLY", "Consumer Staples": "XLP", "Industrials": "XLI",
              "Utilities": "XLU", "Materials": "XLB", "Real Estate": "XLRE", "Communication Services": "XLC"}
ETF_SECTOR = {v: k for k, v in SECTOR_ETF.items()} | {"SMH": "Information Technology", "VNQ": "Real Estate"}
MARKET = "SPY"

LEVEL_MEANING = {
    "Very low": "Moves this small are typical of short-term bond funds and cash-like holdings.",
    "Low": "Moves this size are typical of bond funds and the calmest large companies.",
    "Moderate": "Moves this size are typical of a broad stock index fund in ordinary times.",
    "Elevated": "Moves this size are typical of a single large company, or of the whole market in a nervous spell.",
    "High": "Moves this size are typical of fast-growing or heavily traded stocks, or of the market in a crisis.",
    "Very high": "Moves this size are rare for large companies and usually come with big news, heavy speculation "
                 "or a market shock.",
}


def slug(ticker: str) -> str:
    return ticker.lower()


def path_for(ticker: str, kind: str) -> str:
    return f"/{'etf' if kind == 'etf' else 'risk'}/{slug(ticker)}/"


def anchor(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


# ------------------------------------------------------------------ metadata


def ticker_meta() -> dict[str, dict]:
    """{ticker: {kind, name, sector}} from the price database, else from the risk model file.
    Both are built from the same public sources (Wikipedia's S&P 500 list for names and sectors)."""
    rows = []
    try:
        con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT ticker, kind, COALESCE(name, ''), COALESCE(sector, '') FROM tickers").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        rows = []
    if not rows:
        from .webapp import riskmodel
        m = riskmodel.load()
        if m is not None:
            rows = [(t, m.kinds.get(t, ""), m.names.get(t, ""), m.sectors.get(t, "")) for t in m.tickers]
    out = {t: dict(kind=k, name=n or "", sector=s or "") for t, k, n, s in rows}
    for t, (name, group) in ETF_INFO.items():
        out[t] = dict(kind="etf", name=name, sector=ETF_SECTOR.get(t, ""), group=group)
    for t in config.ETFS:
        out.setdefault(t, dict(kind="etf", name="", sector="", group=""))
    return out


def kind_of(t: str, meta: dict) -> str:
    return "etf" if meta.get(t, {}).get("kind") == "etf" or t in config.ETFS else "stock"


def correlations():
    """The daily risk model (one year of correlations), or None if it has not been built."""
    try:
        from .webapp import riskmodel
        return riskmodel.load()
    except Exception:          # a missing or unreadable file only removes one section
        return None


# ------------------------------------------------------------------ numbers


@dataclass
class Snap:
    """One ticker's headline forecast on one day."""
    ticker: str
    as_of: str
    s5: float
    s21: float
    m5: float
    m21: float

    @property
    def score(self) -> int:
        return risk.score(self.s5, 5)

    @property
    def level(self) -> str:
        return risk.level(self.s5, 5)

    @property
    def vol(self) -> float:          # yearly rate implied by the one-week forecast
        return risk.annualised(self.s5, 5)

    @property
    def vol21(self) -> float:
        return risk.annualised(self.s21, 21)

    @property
    def r5(self):
        return scorecard.pct_range(self.s5, self.m5)

    @property
    def r21(self):
        return scorecard.pct_range(self.s21, self.m21)


def headline_table(cur: pd.DataFrame) -> pd.DataFrame:
    """Headline sigma and range width per (as_of, ticker) with both horizons in one row."""
    d = cur[cur["model"] == live.HEADLINE]
    if d.empty:
        return pd.DataFrame(columns=["as_of", "ticker", "s5", "s21", "m5", "m21"])
    w = d.pivot_table(index=["as_of", "ticker"], columns="horizon", values=["sigma", "mult90"], aggfunc="first")
    out = pd.DataFrame({"s5": w[("sigma", 5)], "s21": w[("sigma", 21)],
                        "m5": w[("mult90", 5)], "m21": w[("mult90", 21)]}).dropna().reset_index()
    return out


def latest_snaps(table: pd.DataFrame) -> dict[str, Snap]:
    if table.empty:
        return {}
    last = table["as_of"].max()
    d = table[table["as_of"] == last]
    return {r.ticker: Snap(r.ticker, r.as_of, r.s5, r.s21, r.m5, r.m21) for r in d.itertuples(index=False)}


def change_pct(now: float, before: float | None) -> float | None:
    return None if before is None or not before > 0 else (now / before - 1) * 100


def change_words(c: float | None) -> str:
    if c is None:
        return ""
    if abs(c) < 5:
        return "about the same as"
    return f"{abs(c):.0f}% {'higher' if c > 0 else 'lower'} than"


def money(x: float) -> str:
    return ("−" if x < 0 else "+") + f"${abs(x):,.0f}"


def sg(x: float, digits: int = 1) -> str:
    return f"{x:+.{digits}f}%".replace("-", "−")


def date_words(s: str) -> str:
    d = pd.Timestamp(s)
    return f"{d:%b} {d.day}, {d.year}"


def history_chart(hist: pd.DataFrame, cur_t: pd.DataFrame, max_points: int = 120) -> dict | None:
    """Past one-week forecasts for one ticker: the 90% range for each day as a bar, and,
    once the week is over, the real move as a dot. x positions are in percent of the width."""
    h5 = cur_t[(cur_t["model"] == live.HEADLINE) & (cur_t["horizon"] == 5)].sort_values("as_of").tail(max_points)
    if len(h5) < 2:
        return None
    pts, ext = [], 0.0
    n = len(h5)
    for i, r in enumerate(h5.itertuples(index=False)):
        lo, hi = scorecard.pct_range(r.sigma, r.mult90)
        moved = (math.exp(r.realized_ret) - 1) * 100 if r.status == "scored" and r.realized_ret == r.realized_ret else None
        inside = bool(r.inside90) if moved is not None else None
        pts.append(dict(as_of=r.as_of, lo=lo, hi=hi, moved=moved, inside=inside))
        ext = max(ext, hi, -lo, abs(moved) if moved is not None else 0)
    top = nice_ceiling(ext * 1.08)
    H, pad = 200, 10                         # svg height in px; top and bottom padding

    def y(v):
        return round(pad + (top - v) / (2 * top) * (H - 2 * pad), 1)
    slot = 100 / n
    for i, p in enumerate(pts):
        p["x"] = round(slot * (i + 0.5), 3)
        p["w"] = round(max(slot * 0.62, 0.25), 3)
        p["x0"] = round(p["x"] - p["w"] / 2, 3)
        p["y_hi"], p["y_lo"] = y(p["hi"]), y(p["lo"])
        p["h"] = round(p["y_lo"] - p["y_hi"], 1)
        p["y_moved"] = y(p["moved"]) if p["moved"] is not None else None
    ticks = [top, top / 2, 0, -top / 2, -top]
    scored = [p for p in pts if p["moved"] is not None]
    def tick_label(v):
        return "0%" if v == 0 else (f"{v:+.0f}%" if abs(v - round(v)) < 1e-9 else f"{v:+.1f}%").replace("-", "−")
    return dict(points=pts, height=H, zero=y(0), ticks=[dict(v=v, y=y(v), label=tick_label(v)) for v in ticks],
                first=pts[0]["as_of"], last=pts[-1]["as_of"], n=n, n_scored=len(scored),
                n_inside=sum(1 for p in scored if p["inside"]), n_pending=n - len(scored),
                label_every=max(1, math.ceil(n / 6)))


def nice_ceiling(x: float) -> float:
    if not x > 0:
        return 1.0
    e = 10 ** math.floor(math.log10(x))
    for m in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if m * e >= x:
            return m * e
    return 10 * e


# ------------------------------------------------------------------ sentences
# Wording rules (checked by tests): describe estimates; never tell the reader what to do;
# no buy, sell or hold language; never say or imply which way a price will move.


def lede(t: str, name: str, s: Snap) -> str:
    lo, hi = s.r5
    who = f"{name} ({t})" if name else t
    return (f"As of the market close on {date_words(s.as_of)}, our estimated 90% range for {who} over the next "
            f"week is {sg(lo)} to {sg(hi)}. That is a {s.level.lower()} level of risk, {s.score} on our 0 to 100 scale. "
            "It estimates how far the price may move, not which way.")


def plain_english(t: str, s: Snap, snaps: dict[str, Snap], models_today: dict[str, float],
                  trend: dict, kind: str) -> list[str]:
    out = []
    lo, hi = s.r5
    lo21, hi21 = s.r21
    out.append(f"On a $10,000 holding, the one-week range works out to roughly {money(100 * lo)} to "
               f"{money(100 * hi)}, and the one-month range to {money(100 * lo21)} to {money(100 * hi21)}. "
               "About one time in ten the real move is expected to fall outside these ranges, and more often "
               "during market shocks.")
    out.append(f"The one-week forecast equals about {s.vol * 100:.0f}% a year, the way volatility is usually quoted. "
               + LEVEL_MEANING[s.level])
    m = snaps.get(MARKET)
    if m and t != MARKET:
        ratio = s.s5 / m.s5 if m.s5 > 0 else math.nan
        if ratio == ratio:
            if ratio > 1.15:
                out.append(f"Its expected one-week swing is about {ratio:.1f} times that of the S&P 500 fund SPY.")
            elif ratio < 0.87:
                out.append(f"Its expected one-week swing is about {ratio:.1f} times that of the S&P 500 fund SPY, "
                           "so smaller than the broad US stock market's.")
            else:
                out.append("Its expected one-week swing is close to that of the S&P 500 fund SPY.")
    naive = models_today.get("naive")
    if naive and naive > 0:
        c = (s.s5 / naive - 1) * 100
        if c > 10:
            out.append(f"The forecast is {c:.0f}% above a simple estimate that assumes the last 21 trading days "
                       "repeat. That usually means the past month was calmer than this "
                       f"{'fund' if kind == 'etf' else 'stock'}'s longer record and the market-wide mood suggest, "
                       "and the models expect some of the usual swing to return.")
        elif c < -10:
            out.append(f"The forecast is {abs(c):.0f}% below a simple estimate that assumes the last 21 trading days "
                       "repeat. That usually means the past month was unusually jumpy, and the models expect part "
                       "of that to fade, as large swings tend to do.")
        else:
            out.append("The forecast is close to a simple estimate that assumes the last 21 trading days repeat, "
                       "so recent swings are in line with what the models expect.")
    parts = [models_today.get(k) for k in ("garch", "har", "lgbm")]
    if all(p and p > 0 for p in parts):
        spread = max(parts) / min(parts) - 1
        if spread < 0.12:
            out.append("The three models behind the headline forecast agree closely today, "
                       f"within {spread * 100:.0f}% of each other.")
        elif spread > 0.35:
            out.append(f"The three models behind the headline forecast disagree today (the largest is "
                       f"{spread * 100:.0f}% above the smallest), which is a reason to treat this estimate "
                       "with extra caution.")
        else:
            out.append(f"The three models behind the headline forecast differ by up to {spread * 100:.0f}%, a normal "
                       "amount; the headline is their average.")
    if s.vol21 > s.vol * 1.08:
        out.append("The one-month forecast implies a higher yearly rate than the one-week forecast. "
                   "The models expect swings to drift up from today's level over the coming weeks.")
    elif s.vol21 < s.vol * 0.92:
        out.append("The one-month forecast implies a lower yearly rate than the one-week forecast. "
                   "The models expect swings to settle somewhat over the coming weeks.")
    return out


def trend_sentence(t: str, trend: dict) -> str:
    n = trend["n_runs"]
    if n <= 1:
        return (f"This is the first daily forecast logged for {t}, so there is no trend yet. "
                "Each trading day adds one, and this section will show whether the estimate is rising or falling.")
    bits = []
    if trend.get("wk") is not None:
        bits.append(f"{change_words(trend['wk'])} a week ago")
    if trend.get("mo") is not None:
        bits.append(f"{change_words(trend['mo'])} a month ago")
    if not bits:
        return (f"{n} daily forecasts have been logged for {t} so far. A week-on-week comparison appears after "
                "6 trading days.")
    return f"The estimated one-week swing is {' and '.join(bits)}."


# ------------------------------------------------------------------ pages


@dataclass
class TickerPage:
    ticker: str
    kind: str
    name: str
    sector: str
    path: str
    snap: Snap
    n_runs: int
    first_run: str
    indexable: bool
    ctx: dict = field(default_factory=dict)


def build_pages(cur: pd.DataFrame, meta: dict | None = None, waves: int | None = None,
                corr_model=None) -> tuple[list[TickerPage], dict]:
    """Everything the ticker pages and the hubs need. `cur` is the ledger's on-time forecasts
    under the current method (the same rows the scorecard counts)."""
    meta = meta if meta is not None else ticker_meta()
    table = headline_table(cur)
    snaps = latest_snaps(table)
    if not snaps:
        return [], dict(snaps={}, pages={})
    by_t = {t: g.sort_values("as_of") for t, g in table.groupby("ticker")}
    cur_by_t = {t: g for t, g in cur.groupby("ticker")}
    last = next(iter(snaps.values())).as_of
    today = cur[cur["as_of"] == last]
    models_today = {(r.ticker, r.model): r.sigma for r in today[today["horizon"] == 5].itertuples(index=False)}
    published = [t for t in published_tickers(waves) if t in snaps]
    paths = {t: path_for(t, kind_of(t, meta)) for t in published}

    # peer groups over the whole universe, not only published tickers
    def group_of(t):
        m = meta.get(t, {})
        if kind_of(t, meta) == "etf":
            return ("etf", m.get("group") or "other")
        return ("stock", m.get("sector") or "")
    groups: dict = {}
    for t in snaps:
        groups.setdefault(group_of(t), []).append(t)

    pages = []
    for t in published:
        s = snaps[t]
        k = kind_of(t, meta)
        m = meta.get(t, {})
        hist = by_t[t]
        n_runs = len(hist)
        prev = hist["s5"].tolist()
        trend = dict(n_runs=n_runs,
                     wk=change_pct(s.s5, prev[-6] if n_runs >= 6 else None),
                     mo=change_pct(s.s5, prev[-22] if n_runs >= 22 else None))
        mt = {mm: models_today.get((t, mm)) for mm in live.MODELS}

        g = group_of(t)
        peers = sorted(groups.get(g, []), key=lambda x: snaps[x].score)
        rank_above = sum(1 for p in peers if snaps[p].s5 < s.s5)
        near = sorted((p for p in peers if p != t), key=lambda p: abs(snaps[p].s5 - s.s5))[:5]
        near = sorted(near + [t], key=lambda p: -snaps[p].s5)
        if k == "etf":
            group_label = ETF_GROUPS.get(g[1], "Other funds")
            peer_noun = "funds in the same group"
        else:
            group_label = g[1] or "Unclassified"
            peer_noun = f"{group_label} stocks in the S&P 500"
        below = len(peers) - 1 - rank_above
        if len(peers) < 2 or not g[1]:
            peer_sentence = ""
        elif below == 0:
            peer_sentence = f"Of the {len(peers)} {peer_noun} we forecast, {t} has the largest expected one-week swing."
        elif rank_above == 0:
            peer_sentence = f"Of the {len(peers)} {peer_noun} we forecast, {t} has the smallest expected one-week swing."
        else:
            peer_sentence = (f"Of the {len(peers)} {peer_noun} we forecast, {t}'s expected one-week swing is larger "
                             f"than {rank_above} and smaller than {below}.")

        related = []
        if k == "stock":
            se = SECTOR_ETF.get(m.get("sector", ""))
            if se:
                related.append(se)
            related.append(MARKET)
        else:
            sec = ETF_SECTOR.get(t)
            if sec:
                related += sorted((p for p in groups.get(("stock", sec), []) if p in paths),
                                  key=lambda p: -snaps[p].s5)[:6]
            related += [p for p in groups.get(g, []) if p != t and p in paths][:6]
            if t != MARKET:
                related.append(MARKET)
        related = list(dict.fromkeys(p for p in related if p in snaps and p != t))

        moves_with = []
        cm = corr_model if corr_model is not None else None
        if cm is not None and cm.has(t):
            i = cm.tickers.index(t)
            row = cm.corr[i]
            order = np.argsort(-row)
            for j in order:
                u = cm.tickers[j]
                if u == t or u not in snaps or u == "CASH":
                    continue
                moves_with.append(dict(ticker=u, corr=float(row[j]), path=paths.get(u),
                                       name=meta.get(u, {}).get("name", "")))
                if len(moves_with) == 5:
                    break

        hs = [scorecard.score_horizon(cur_by_t[t], h) for h in config.HORIZONS]
        chart = history_chart(hist, cur_by_t[t])
        pages.append(TickerPage(
            ticker=t, kind=k, name=m.get("name", ""), sector=m.get("sector", ""), path=paths[t], snap=s,
            n_runs=n_runs, first_run=hist["as_of"].iloc[0], indexable=n_runs >= INDEX_MIN_DAYS,
            ctx=dict(trend=trend, trend_text=trend_sentence(t, trend),
                     text=plain_english(t, s, snaps, mt, trend, k),
                     lede=lede(t, m.get("name", ""), s), group_label=group_label,
                     group_anchor=anchor(group_label), peer_sentence=peer_sentence,
                     peer_scores=[dict(ticker=p, score=snaps[p].score) for p in peers if p != t],
                     near=[dict(ticker=p, name=meta.get(p, {}).get("name", ""), snap=snaps[p],
                                path=paths.get(p), me=p == t) for p in near],
                     related=[dict(ticker=p, name=meta.get(p, {}).get("name", ""), path=paths.get(p),
                                   snap=snaps[p]) for p in related],
                     moves_with=moves_with, horizons=hs, chart=chart,
                     models_today={mm: v for mm, v in mt.items() if v})))

    # hub data: every published page, plus a summary of every group in the universe
    def summary(keys):
        rows = []
        for g in keys:
            ts = groups.get(g, [])
            if not ts:
                continue
            sc = sorted(snaps[x].s5 for x in ts)
            med = sc[len(sc) // 2]
            label = ETF_GROUPS.get(g[1], "Other funds") if g[0] == "etf" else (g[1] or "Unclassified")
            rows.append(dict(label=label, anchor=anchor(label), n=len(ts), median_level=risk.level(med, 5),
                             median_score=risk.score(med, 5), median_vol=risk.annualised(med, 5),
                             pages=sorted((p for p in pages if group_of(p.ticker) == g), key=lambda p: -p.snap.s5)))
        return sorted(rows, key=lambda r: -r["median_score"])
    hubs = dict(
        # stocks with no sector on file (for example just removed from the index) are left out of the summary
        stock=summary([g for g in groups if g[0] == "stock" and g[1]]),
        etf=summary([("etf", k) for k in ETF_GROUPS] + [g for g in groups if g[0] == "etf" and g[1] not in ETF_GROUPS]),
    )
    return pages, dict(snaps=snaps, pages={p.ticker: p for p in pages}, hubs=hubs, as_of=last,
                       n_stocks=sum(len(v) for g, v in groups.items() if g[0] == "stock"),
                       n_etfs=sum(len(v) for g, v in groups.items() if g[0] == "etf"))


def page_title(p: TickerPage, site_name: str) -> str:
    who = f"{p.name} ({p.ticker})" if p.name else p.ticker
    return f"{who} volatility forecast and risk level | {site_name}"


def page_description(p: TickerPage) -> str:
    lo, hi = p.snap.r5
    return (f"{p.ticker} estimated 90% range for the next week: {sg(lo)} to {sg(hi)} "
            f"({p.snap.level.lower()} risk) as of {date_words(p.snap.as_of)}. How past forecasts scored, "
            "and how it compares with peers. Estimates, not advice.")


# ------------------------------------------------------------------ next wave helper


def next_wave(size: int = 100) -> list[str]:
    """Suggest the next batch: unpublished tickers with the highest median daily dollar volume
    over the last year (a rough stand-in for how many people follow them). Run it, check the
    list, then paste it into WAVES. Used once per wave, so the waves stay fixed."""
    done = set(published_tickers(len(WAVES)))
    con = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
    try:
        df = pd.read_sql("SELECT ticker, date, close * volume AS dv FROM prices "
                         "WHERE date >= date((SELECT MAX(date) FROM prices), '-365 day')", con)
        kinds = dict(con.execute("SELECT ticker, kind FROM tickers").fetchall())
        current = {t for (t,) in con.execute("SELECT ticker FROM membership WHERE end_date IS NULL")}
    finally:
        con.close()
    med = df.groupby("ticker")["dv"].median().sort_values(ascending=False)
    ok = [t for t in med.index if t not in done and (kinds.get(t) == "etf" or t in current)]
    return ok[:size]


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] == ["next-wave"]:
        print(", ".join(f'"{t}"' for t in next_wave(int(sys.argv[2]) if len(sys.argv) > 2 else 100)))
    else:
        print("usage: python -m tremor.tickerpages next-wave [size]")
