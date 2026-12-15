"""Does Tiingo have prices for the S&P 500 companies our free Yahoo feed is missing?

Background: the free Yahoo feed has no (or patchy) prices for about 370 former
S&P 500 members, mostly companies that went bust, were bought or were renamed.
Leaving them out makes the past look calmer than it was (survivorship bias).
Tiingo is the paid feed we are considering. Its free "Starter" account lets us
test coverage before paying anything.

What this does, in two steps:

1. Catalogue check (no key needed, a few seconds). Tiingo publishes a free list
   of every symbol it covers with first and last price dates. We compare those
   dates with each missing company's time in the index.

2. Price check (needs TIINGO_API_KEY). For each missing ticker we ask Tiingo
   for daily prices over that company's time in the index and count how many
   trading days come back with an adjusted close. Answers are saved in
   data/tiingo_cache/, so the script can be stopped (Ctrl+C) and restarted
   at any time without repeating a request.

Free-tier limits (Dec 2026): 50 requests per hour, 1,000 per day, 500
different symbols per month, 1 GB per month. One ticker = one request, so the
script waits 75 seconds between requests (48 per hour). Checking all ~370
tickers takes about 8 hours; leave it running overnight. Tickers are checked
in an order spread across the years, so even a short run gives a fair sample.

Run:
    python tools/tiingo_coverage.py --catalogue-only   # step 1 only, no key
    python tools/tiingo_coverage.py                    # step 1, then step 2
    python tools/tiingo_coverage.py --max-requests 45  # stop after about an hour

The report is printed and saved to reports/tiingo_coverage.txt, with one line
per index stint in reports/tiingo_coverage_stints.csv. The report holds only
counts, no Tiingo prices.

The key is read from the TIINGO_API_KEY environment variable and is never
written to disk or printed. Never put the key in a file inside this repository.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
INPUTS = Path(__file__).resolve().parent / "coverage"
CACHE = ROOT / "data" / "tiingo_cache"
REPORTS = ROOT / "reports"

CATALOGUE_URL = "https://apimedia.tiingo.com/docs/tiingo/daily/supported_tickers.zip"
PRICES_URL = "https://api.tiingo.com/tiingo/daily/{ticker}/prices?startDate={start}&endDate={end}"
PAUSE_SECONDS = 75          # 48 requests an hour, under the free tier's 50
UA = {"User-Agent": "coverage-check/1.0"}


# ------------------------------------------------------------------ inputs
def load_inputs():
    stints = pd.read_csv(INPUTS / "missing_on_yahoo.csv", keep_default_na=False)
    cal = pd.Index(pd.read_csv(INPUTS / "trading_days.csv")["date"])
    years = pd.read_csv(INPUTS / "members_by_year.csv")
    return stints, cal, years


def spread_order(stints: pd.DataFrame) -> list[str]:
    """Tickers ordered round-robin by the year they joined our window, so the
    first N checked are spread over 2005-2026 rather than all from 2005."""
    first = stints.groupby("ticker")["first_day"].min().str[:4]
    buckets = [sorted(g.index) for _, g in first.groupby(first)]
    order = []
    while any(buckets):
        for b in buckets:
            if b:
                order.append(b.pop(0))
    return order


# ------------------------------------------------------------------ step 1
def catalogue(refresh_days: int = 7) -> pd.DataFrame:
    path = CACHE / "supported_tickers.csv"
    if not path.exists() or time.time() - path.stat().st_mtime > refresh_days * 86400:
        print("Downloading Tiingo's list of covered symbols ...")
        req = urllib.request.Request(CATALOGUE_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            z = zipfile.ZipFile(io.BytesIO(r.read()))
        CACHE.mkdir(parents=True, exist_ok=True)
        path.write_bytes(z.read(z.namelist()[0]))
    cat = pd.read_csv(path, keep_default_na=False)
    cat["ticker"] = cat["ticker"].str.upper()
    return cat


def catalogue_match(stints: pd.DataFrame, cat: pd.DataFrame) -> pd.DataFrame:
    """For each stint: is the symbol in Tiingo's list, and do its listed dates
    overlap the stint? Several companies can have used the same symbol."""
    cat = cat[cat["assetType"].str.lower().eq("stock")]
    by = {t: g for t, g in cat.groupby("ticker")}
    out = []
    for r in stints.itertuples():
        g = by.get(r.ticker)
        if g is None:
            out.append(("not listed", ""))
            continue
        spans = [(s, e or "9999-12-31") for s, e in zip(g["startDate"], g["endDate"]) if s]
        hit = [f"{s}..{e}" for s, e in spans if s <= r.last_day and e >= r.first_day]
        if not hit:
            out.append(("listed, other dates", "; ".join(f"{s}..{e}" for s, e in spans)))
        elif any(s <= r.first_day and e >= r.last_day for s, e in spans):
            out.append(("listed, covers stint", "; ".join(hit)))
        else:
            out.append(("listed, partial", "; ".join(hit)))
    stints = stints.copy()
    stints["catalogue"] = [o[0] for o in out]
    stints["catalogue_dates"] = [o[1] for o in out]
    return stints


# ------------------------------------------------------------------ step 2
class RateLimited(Exception):
    pass


def fetch_prices(ticker: str, start: str, end: str, key: str) -> dict:
    """One request. Returns {"status": ..., "dates": [days with adjClose > 0]}."""
    url = PRICES_URL.format(ticker=urllib.request.quote(ticker), start=start, end=end)
    req = urllib.request.Request(url, headers={**UA, "Authorization": f"Token {key}",
                                               "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace")[:300]
        if e.code == 429 or "limit" in msg.lower():
            raise RateLimited(msg)
        if e.code in (401, 403):
            sys.exit(f"Tiingo refused the key (HTTP {e.code}): {msg}\n"
                     "Check that TIINGO_API_KEY is set to the token on your Tiingo account page.")
        if e.code == 404:
            return {"status": "not found", "dates": []}
        return {"status": f"http {e.code}: {msg}", "dates": []}
    data = json.loads(body)
    if isinstance(data, dict):                    # Tiingo puts some errors in a JSON object
        detail = str(data.get("detail", data))
        if "limit" in detail.lower():
            raise RateLimited(detail)
        return {"status": f"error: {detail[:200]}", "dates": []}
    dates = sorted({row["date"][:10] for row in data
                    if row.get("adjClose") not in (None, 0) and row["adjClose"] > 0})
    return {"status": "ok" if dates else "no rows", "dates": dates}


def check_prices(stints: pd.DataFrame, key: str, max_requests: int | None) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    span = stints.groupby("ticker").agg(first=("first_day", "min"), last=("last_day", "max"))
    todo = [t for t in spread_order(stints) if not (CACHE / f"{t}.json").exists()]
    done = len(span) - len(todo)
    print(f"Price check: {done} of {len(span)} tickers already cached, {len(todo)} to go.")
    if todo:
        hours = len(todo if max_requests is None else todo[:max_requests]) * PAUSE_SECONDS / 3600
        print(f"This will take about {hours:.1f} hours. Ctrl+C stops it safely; "
              "run the same command again to continue.")
    sent = 0
    for t in todo:
        if max_requests is not None and sent >= max_requests:
            print(f"Stopped after {sent} requests (--max-requests).")
            break
        if sent:
            time.sleep(PAUSE_SECONDS)
        try:
            res = fetch_prices(t, span.at[t, "first"], span.at[t, "last"], key)
        except RateLimited as e:
            print(f"Tiingo says a usage limit was reached: {e}\n"
                  "Results so far are saved. Wait an hour (or until tomorrow), then run again.")
            break
        except urllib.error.URLError as e:
            print(f"Network problem on {t}: {e}. Results so far are saved; run again later.")
            break
        sent += 1
        (CACHE / f"{t}.json").write_text(json.dumps(res))
        print(f"  [{done + sent}/{len(span)}] {t}: {res['status']}, {len(res['dates'])} days",
              flush=True)


def price_results(stints: pd.DataFrame, cal: pd.Index) -> pd.DataFrame:
    stints = stints.copy()
    status, days = [], []
    for r in stints.itertuples():
        p = CACHE / f"{r.ticker}.json"
        if not p.exists():
            status.append("not checked yet")
            days.append(None)
            continue
        res = json.loads(p.read_text())
        got = set(res["dates"])
        window = cal[(cal >= r.first_day) & (cal <= r.last_day)]
        status.append(res["status"])
        days.append(sum(d in got for d in window))
    stints["tiingo_status"] = status
    stints["tiingo_days"] = days
    stints["tiingo_coverage"] = [None if d is None else round(d / n, 4)
                                 for d, n in zip(days, stints["trading_days"])]
    return stints


# ------------------------------------------------------------------ report
def by_year(stints: pd.DataFrame, cal: pd.Index, years: pd.DataFrame, cached: dict) -> pd.DataFrame:
    """Per year: of the missing stock-days, how many fall in stints we have
    checked, and what share of those Tiingo returned prices for."""
    rows = []
    checked = stints[stints["tiingo_days"].notna()]
    for y in years.itertuples():
        lo, hi = f"{y.year}-01-01", f"{y.year}-12-31"
        stint_days = tiingo_days = 0
        for r in checked.itertuples():
            a, b = max(lo, r.first_day), min(hi, r.last_day)
            if a > b:
                continue
            window = cal[(cal >= a) & (cal <= b)]
            got = cached[r.ticker]
            stint_days += len(window)
            tiingo_days += sum(d in got for d in window)
        missing = y.member_stock_days - y.yahoo_stock_days
        fill = tiingo_days / stint_days if stint_days else None
        est = None if fill is None else (y.yahoo_stock_days + missing * fill) / y.member_stock_days
        rows.append({"year": y.year, "yahoo_now": y.yahoo_coverage,
                     "missing_days": missing, "checked_days": stint_days,
                     "tiingo_fill": None if fill is None else round(fill, 3),
                     "est_with_tiingo": None if est is None else round(est, 3)})
    return pd.DataFrame(rows)


def pct(x):
    return "   -  " if x is None or pd.isna(x) else f"{100 * x:5.1f}%"


def report(stints: pd.DataFrame, yearly: pd.DataFrame | None) -> str:
    L = []
    n_t = stints["ticker"].nunique()
    L.append("Tiingo coverage of S&P 500 members missing from the free Yahoo feed")
    L.append(f"Generated {pd.Timestamp.now(tz='UTC'):%Y-%m-%d %H:%M} UTC")
    L.append(f"Input: {len(stints)} index stints ({n_t} tickers) where Yahoo has under 95% "
             "of the trading days.")
    L.append("")
    if "catalogue" in stints:
        L.append("Step 1: Tiingo's published symbol list (dates as Tiingo lists them)")
        c = stints["catalogue"].value_counts()
        for k in ["listed, covers stint", "listed, partial", "listed, other dates", "not listed"]:
            L.append(f"  {k:<24}{c.get(k, 0):>5} stints")
        L.append("  'other dates' usually means the symbol now belongs to a different company.")
        L.append("")
    if "tiingo_status" in stints:
        chk = stints[stints["tiingo_days"].notna()]
        L.append(f"Step 2: actual price requests ({chk['ticker'].nunique()} of {n_t} tickers checked)")
        if len(chk):
            full = (chk["tiingo_coverage"] >= 0.95).sum()
            part = ((chk["tiingo_coverage"] > 0) & (chk["tiingo_coverage"] < 0.95)).sum()
            none = (chk["tiingo_coverage"] == 0).sum()
            L.append(f"  95%+ of the stint's days      {full:>5} stints")
            L.append(f"  some days                     {part:>5} stints")
            L.append(f"  no days                       {none:>5} stints")
            share = chk["tiingo_days"].sum() / chk["trading_days"].sum()
            L.append(f"  Share of missing stock-days Tiingo returned: {pct(share)}")
        L.append("")
    if yearly is not None:
        L.append("By year (share of S&P 500 member stock-days with prices)")
        L.append("  year  Yahoo now  missing days  checked days  Tiingo fills  est. Yahoo+Tiingo")
        for r in yearly.itertuples():
            L.append(f"  {r.year}    {pct(r.yahoo_now)}     {r.missing_days:>8}      "
                     f"{r.checked_days:>8}        {pct(r.tiingo_fill)}         {pct(r.est_with_tiingo)}")
        L.append("  'est.' assumes unchecked missing names are filled at the same rate as checked")
        L.append("  ones in that year. It becomes exact once every ticker is checked.")
        L.append("")
        nf = stints[stints["tiingo_status"].isin(["not found", "no rows"])]
        if len(nf):
            L.append(f"Tickers with no Tiingo prices ({nf['ticker'].nunique()}). Some are renames "
                     "(for example ABC is now COR); those may exist under the new symbol:")
            names = sorted(nf["ticker"].unique())
            for i in range(0, len(names), 12):
                L.append("  " + " ".join(names[i:i + 12]))
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--catalogue-only", action="store_true",
                    help="only compare with Tiingo's published symbol list (no key needed)")
    ap.add_argument("--max-requests", type=int, default=None,
                    help="stop after this many price requests (45 is about an hour)")
    a = ap.parse_args()

    stints, cal, years = load_inputs()
    try:
        stints = catalogue_match(stints, catalogue())
    except Exception as e:      # the price check still works without the catalogue
        print(f"Could not read Tiingo's symbol list ({e}); skipping step 1.")

    yearly = None
    if not a.catalogue_only:
        key = os.environ.get("TIINGO_API_KEY", "").strip()
        if not key:
            sys.exit("TIINGO_API_KEY is not set. See the README section "
                     "'Checking Tiingo coverage' for how to set it.")
        try:
            check_prices(stints, key, a.max_requests)
        except KeyboardInterrupt:
            print("\nStopped. Results so far are saved; run again to continue.")
        stints = price_results(stints, cal)
        cached = {t: set(json.loads((CACHE / f"{t}.json").read_text())["dates"])
                  for t in stints["ticker"].unique() if (CACHE / f"{t}.json").exists()}
        yearly = by_year(stints, cal, years, cached)

    text = report(stints, yearly)
    print("\n" + text)
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "tiingo_coverage.txt").write_text(text + "\n")
    stints.to_csv(REPORTS / "tiingo_coverage_stints.csv", index=False)
    print(f"\nSaved {REPORTS / 'tiingo_coverage.txt'} and tiingo_coverage_stints.csv")


if __name__ == "__main__":
    main()
