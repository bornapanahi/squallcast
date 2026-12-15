"""SQLite storage. One file, three tables:

prices      daily bars per ticker (split/dividend adjusted)
tickers     what each ticker is (stock, etf, aux)
membership  when each stock was IN the S&P 500 (point-in-time, to limit survivorship bias)
"""
import sqlite3
from contextlib import contextmanager

import pandas as pd

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickers (
    ticker TEXT PRIMARY KEY,
    kind   TEXT NOT NULL,           -- 'stock' | 'etf' | 'aux'
    name   TEXT,
    sector TEXT
);
CREATE TABLE IF NOT EXISTS prices (
    ticker TEXT NOT NULL,
    date   TEXT NOT NULL,           -- ISO yyyy-mm-dd
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (ticker, date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS membership (
    ticker     TEXT NOT NULL,
    start_date TEXT NOT NULL,       -- first day in the index (inclusive)
    end_date   TEXT,                -- last day in the index (NULL = still in)
    PRIMARY KEY (ticker, start_date)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


@contextmanager
def connect(path=None):
    path = path or config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def upsert_prices(con, df: pd.DataFrame) -> int:
    """df columns: ticker, date, open, high, low, close, volume."""
    rows = list(df[["ticker", "date", "open", "high", "low", "close", "volume"]]
                .itertuples(index=False, name=None))
    con.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)


def load_field(con, field="close") -> pd.DataFrame:
    """Wide table: rows = dates, columns = tickers."""
    assert field in {"open", "high", "low", "close", "volume"}
    df = pd.read_sql(f"SELECT ticker, date, {field} AS v FROM prices", con, parse_dates=["date"])
    return df.pivot(index="date", columns="ticker", values="v").sort_index()
