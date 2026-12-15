"""Which tickers we track, and WHEN each stock was in the S&P 500.

Why "when" matters (survivorship bias): if we only study today's 500 companies,
we silently drop every company that crashed, got acquired or was kicked out.
That makes the past look calmer than it was. So we store point-in-time
membership and only evaluate a stock on days it was actually in the index.

Sources
- Membership history: github.com/fja05680/sp500 (MIT licence, 1996 to today).
- Names and sectors: Wikipedia "List of S&P 500 companies".
"""
import io
import urllib.request

import pandas as pd

from . import config

MEMBERSHIP_URL = ("https://raw.githubusercontent.com/fja05680/sp500/master/"
                  "sp500_ticker_start_end.csv")
WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
_UA = {"User-Agent": "Mozilla/5.0 (compatible; research-script)"}


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def yahoo_symbol(t: str) -> str:
    """Yahoo writes BRK.B as BRK-B."""
    return t.strip().upper().replace(".", "-")


def fetch_membership() -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(_get(MEMBERSHIP_URL)))
    df["ticker"] = df["ticker"].map(yahoo_symbol)
    df["end_date"] = df["end_date"].where(df["end_date"].notna(), None)
    return df[["ticker", "start_date", "end_date"]].drop_duplicates(["ticker", "start_date"])


def fetch_current_info() -> pd.DataFrame:
    html = _get(WIKI_URL).decode("utf-8")
    t = pd.read_html(io.StringIO(html))[0]
    return pd.DataFrame({
        "ticker": t["Symbol"].map(yahoo_symbol),
        "name": t["Security"],
        "sector": t["GICS Sector"],
        "date_added": pd.to_datetime(t["Date added"], errors="coerce").dt.strftime("%Y-%m-%d"),
    })


def refresh(con) -> dict:
    """Rebuild the tickers + membership tables. Returns a small summary."""
    mem = fetch_membership()
    # keep only stocks that were members at some point since our start date
    relevant = mem[(mem["end_date"].isna()) | (mem["end_date"] >= config.START_DATE)]
    info = fetch_current_info().set_index("ticker")

    con.execute("DELETE FROM membership")
    con.executemany("INSERT INTO membership VALUES (?,?,?)",
                    list(relevant.itertuples(index=False, name=None)))

    rows = []
    for t in sorted(set(relevant["ticker"]) | set(info.index)):
        name = info["name"].get(t)
        sector = info["sector"].get(t)
        rows.append((t, "stock", name, sector))
    rows += [(t, "etf", None, None) for t in config.ETFS]
    rows += [(t, "aux", None, None) for t in config.AUX_TICKERS]
    con.executemany("INSERT OR REPLACE INTO tickers VALUES (?,?,?,?)", rows)

    # current members per Wikipedia that the history file does not list as current
    current_hist = set(mem[mem["end_date"].isna()]["ticker"])
    missing = sorted(set(info.index) - current_hist)
    today = pd.Timestamp.today().strftime("%Y-%m-%d")
    for t in missing:   # added after the history file's last update: use Wikipedia's "Date added"
        added = info["date_added"].get(t)
        con.execute("INSERT OR IGNORE INTO membership VALUES (?,?,NULL)",
                    (t, added if isinstance(added, str) else today))
    return {"stocks_ever": len(set(relevant["ticker"])), "current_wiki": len(info),
            "wiki_not_in_history": missing, "etfs": len(config.ETFS)}


def membership_mask(con, dates: pd.DatetimeIndex, tickers) -> pd.DataFrame:
    """True where (date, ticker) is 'in universe' on that date.
    ETFs are always in. Stocks only while they were S&P 500 members."""
    mask = pd.DataFrame(False, index=dates, columns=list(tickers))
    kinds = dict(con.execute("SELECT ticker, kind FROM tickers").fetchall())
    for t in mask.columns:
        if kinds.get(t) == "etf":
            mask[t] = True
    for t, s, e in con.execute("SELECT ticker, start_date, end_date FROM membership"):
        if t in mask.columns:
            sl = slice(pd.Timestamp(s), pd.Timestamp(e) if e else None)
            mask.loc[sl, t] = True
    return mask
