"""Download daily prices from Yahoo Finance into SQLite.

Run:  python -m tremor.ingest            (full history, first time)
      python -m tremor.ingest --days 10  (daily top-up)

Prices are split- and dividend-adjusted (auto_adjust), so a 2-for-1 split does
not look like a 50% crash to the volatility models.
"""
import argparse
import logging
import time

import pandas as pd
import yfinance as yf

from . import config, db, universe

log = logging.getLogger("tremor.ingest")


def _tidy(raw: pd.DataFrame, tickers: list[str]) -> pd.DataFrame:
    """yfinance wide frame -> long rows (ticker, date, open, high, low, close, volume)."""
    out = []
    for t in tickers:
        try:
            d = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
        except KeyError:
            continue
        d = d.dropna(subset=["Close"])
        d = d[(d["Close"] > 0)]
        if d.empty:
            continue
        out.append(pd.DataFrame({
            "ticker": t,
            "date": d.index.strftime("%Y-%m-%d"),
            "open": d["Open"].values, "high": d["High"].values,
            "low": d["Low"].values, "close": d["Close"].values,
            "volume": d["Volume"].values,
        }))
    cols = ["ticker", "date", "open", "high", "low", "close", "volume"]
    return pd.concat(out) if out else pd.DataFrame(columns=cols)


def download(tickers: list[str], start: str, batch: int = 40, pause: float = 1.0) -> pd.DataFrame:
    frames = []
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        for attempt in range(3):
            try:
                raw = yf.download(chunk, start=start, auto_adjust=True, group_by="ticker",
                                  progress=False, threads=True)
                break
            except Exception as e:  # network hiccup: wait and retry
                log.warning("batch %d failed (%s), retry %d", i, e, attempt + 1)
                time.sleep(5 * (attempt + 1))
        else:
            continue
        frames.append(_tidy(raw, chunk))
        log.info("downloaded %d/%d tickers", min(i + batch, len(tickers)), len(tickers))
        time.sleep(pause)
    return pd.concat(frames) if frames else pd.DataFrame()


def run(days: int | None = None) -> dict:
    with db.connect() as con:
        summary = universe.refresh(con)
        tickers = [r[0] for r in con.execute("SELECT ticker FROM tickers ORDER BY ticker")]
        start = config.START_DATE
        if days:
            start = (pd.Timestamp.today() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
        df = download(tickers, start)
        n = db.upsert_prices(con, df) if len(df) else 0
        got = set(df["ticker"]) if len(df) else set()
        summary.update(rows_written=n, tickers_requested=len(tickers),
                       tickers_with_data=len(got),
                       no_data=sorted(set(tickers) - got))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('last_ingest', ?)",
                    (pd.Timestamp.now(tz="UTC").isoformat(),))
    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None, help="only refresh the last N days")
    a = ap.parse_args()
    s = run(a.days)
    nd = s.pop("no_data")
    print(s)
    print(f"{len(nd)} tickers returned no data (mostly delisted): {nd[:25]} ...")
