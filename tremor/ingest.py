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


def rescaled_tickers(con, new: pd.DataFrame, tol: float = 1e-6) -> list[str]:
    """Tickers whose freshly downloaded closes differ from the stored closes on
    days we already had (a sign the vendor re-adjusted the whole history)."""
    old = pd.read_sql("SELECT ticker, date, close FROM prices WHERE date >= ?", con,
                      params=(new["date"].min(),))
    m = new[["ticker", "date", "close"]].merge(old, on=["ticker", "date"], suffixes=("", "_old"))
    bad = (m["close"] / m["close_old"] - 1).abs() > tol
    return sorted(m.loc[bad, "ticker"].unique())


def run(days: int | None = None, source=None) -> dict:
    """source: a tremor.sources.PriceSource. Default comes from config.PRICE_SOURCE."""
    from . import sources
    source = source or sources.get_source()
    with db.connect() as con:
        summary = universe.refresh(con)
        tickers = [r[0] for r in con.execute("SELECT ticker FROM tickers ORDER BY ticker")]
        start = config.START_DATE
        if days:
            start = (pd.Timestamp.today() - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
            # always overlap a week of stored data, so a re-adjusted history is detectable
            last = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
            if last:
                start = min(start, (pd.Timestamp(last) - pd.Timedelta(days=7)).strftime("%Y-%m-%d"))
        df = source.fetch(tickers, start)
        if days and len(df):
            # Adjusted prices are rescaled back through history whenever a split or
            # dividend happens. A short top-up would then leave a fake jump where new
            # rows meet old ones. If any overlapping day disagrees with what we stored,
            # re-download that ticker's full history.
            stale = rescaled_tickers(con, df)
            if stale:
                log.info("re-downloading full history for %d re-adjusted tickers", len(stale))
                full = source.fetch(stale, config.START_DATE)
                df = pd.concat([df[~df["ticker"].isin(stale)], full], ignore_index=True)
                summary["re_adjusted"] = stale
        n = db.upsert_prices(con, df) if len(df) else 0
        got = set(df["ticker"]) if len(df) else set()
        summary.update(rows_written=n, tickers_requested=len(tickers),
                       tickers_with_data=len(got),
                       no_data=sorted(set(tickers) - got))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('last_ingest', ?)",
                    (pd.Timestamp.now(tz="UTC").isoformat(),))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('price_source', ?)", (source.name,))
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
