"""Build the list of S&P 500 stints that the free Yahoo feed is missing.

A "stint" is one continuous period a company spent in the S&P 500 (some
companies left and came back, so they have more than one). For every stint
since config.START_DATE we ask Yahoo for prices and measure what share of the
stint's trading days it returns. Stints with less than 95% are written to
tools/coverage/missing_on_yahoo.csv. That list is the input for
tools/tiingo_coverage.py.

Also written:
  tools/coverage/trading_days.csv     every US trading day since START_DATE
  tools/coverage/members_by_year.csv  per year: index-member stock-days, and
                                      how many of them Yahoo has prices for

Run (needs network access to Yahoo, ~5 minutes):
    python tools/build_missing_list.py
"""
import logging
import sys
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tremor import config, universe  # noqa: E402

OUT = Path(__file__).resolve().parent / "coverage"
THRESHOLD = 0.95


def yahoo_dates(tickers, batch):
    """{ticker: set of yyyy-mm-dd dates with a positive close}"""
    have = {}
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        raw = yf.download(chunk, start=config.START_DATE, auto_adjust=True,
                          group_by="ticker", progress=False, threads=batch > 20)
        for t in chunk:
            try:
                c = raw[t]["Close"].dropna()
            except KeyError:
                continue
            c = c[c > 0]
            if len(c):
                have[t] = set(c.index.strftime("%Y-%m-%d"))
        print(f"  Yahoo: {min(i + batch, len(tickers))}/{len(tickers)} tickers", flush=True)
        time.sleep(1)
    return have


def stint_rows(mem, cal, have):
    rows = []
    for t, s, e in mem[["ticker", "start_date", "end_date"]].itertuples(index=False):
        lo = max(s, config.START_DATE)
        hi = e if isinstance(e, str) else "9999-12-31"
        days = cal[(cal >= lo) & (cal <= hi)]
        if len(days) == 0:
            continue
        got = have.get(t, set())
        covered = sum(d in got for d in days)
        rows.append({"ticker": t, "start_date": s, "end_date": e if isinstance(e, str) else "",
                     "first_day": days[0], "last_day": days[-1], "trading_days": len(days),
                     "yahoo_days": covered, "yahoo_coverage": round(covered / len(days), 4)})
    return pd.DataFrame(rows)


def main():
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    OUT.mkdir(parents=True, exist_ok=True)
    mem = universe.fetch_membership()
    mem = mem[mem["end_date"].isna() | (mem["end_date"] >= config.START_DATE)]
    tickers = sorted(mem["ticker"].unique())
    print(f"{len(tickers)} tickers were S&P 500 members at some point since {config.START_DATE}")

    have = yahoo_dates(tickers, batch=50)
    # Trading calendar: any day on which many stocks traded.
    counts = pd.Series([d for s in have.values() for d in s]).value_counts()
    cal = pd.Index(sorted(counts[counts > 50].index))

    st = stint_rows(mem, cal, have)
    # Yahoo sometimes drops tickers in big batches. Ask again, slowly, for the weak ones.
    retry = sorted(st.loc[st["yahoo_coverage"] < THRESHOLD, "ticker"].unique())
    print(f"re-checking {len(retry)} tickers one small batch at a time")
    for t, d in yahoo_dates(retry, batch=10).items():
        have[t] = have.get(t, set()) | d
    st = stint_rows(mem, cal, have)

    pd.DataFrame({"date": cal}).to_csv(OUT / "trading_days.csv", index=False)
    missing = st[st["yahoo_coverage"] < THRESHOLD].sort_values(["first_day", "ticker"])
    missing.to_csv(OUT / "missing_on_yahoo.csv", index=False)

    years = []
    for y in range(int(cal[0][:4]), int(cal[-1][:4]) + 1):
        ydays = set(cal[(cal >= f"{y}-01-01") & (cal <= f"{y}-12-31")])
        member = covered = 0
        for r in st.itertuples():
            days = [d for d in ydays if r.first_day <= d <= r.last_day]
            member += len(days)
            got = have.get(r.ticker, set())
            covered += sum(d in got for d in days)
        years.append({"year": y, "member_stock_days": member, "yahoo_stock_days": covered,
                      "yahoo_coverage": round(covered / member, 4) if member else None})
    pd.DataFrame(years).to_csv(OUT / "members_by_year.csv", index=False)

    print(f"{len(missing)} stints ({missing['ticker'].nunique()} tickers) have under "
          f"{THRESHOLD:.0%} Yahoo coverage -> {OUT / 'missing_on_yahoo.csv'}")
    print(pd.DataFrame(years).to_string(index=False))


if __name__ == "__main__":
    main()
