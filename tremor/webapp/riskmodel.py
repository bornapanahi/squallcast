"""The correlation model: how closely each pair of tickers has moved together.

    python -m tremor.webapp.riskmodel        # rebuild data/riskmodel.npz from the price database

Built once a day by the daily job, after prices are updated. The result is one
small file (about 1 MB) holding the correlation matrix, the latest closing prices
and each ticker's name and sector. The web app reads only this file and the
forecast ledger, so it never needs the large price database.

Method:
1. Daily log returns over the last 252 trading days (about one year), using
   only days up to the as-of date.
2. Plain correlation for every pair of tickers with at least 126 shared days.
3. Shrinkage: each correlation is pulled 20% of the way towards the average
   correlation of all pairs. Measured correlations are noisy, and the noise
   can make a hand-picked group of holdings look better diversified than it is.
   Pulling towards the average is the standard remedy (Ledoit and Wolf, 2004,
   use the same target; we use a fixed weight instead of their estimated one).
   Honest note: in our backtest on random portfolios, shrinkage of 0%, 20% and
   40% gave almost identical results (reports/portfolio_validation.txt). The
   20% is kept as a cheap precaution, not because the test showed a gain.
4. A small repair step so the matrix is mathematically valid (no negative variances).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .. import config

log = logging.getLogger("tremor.riskmodel")

WINDOW = 252          # trading days of history
MIN_OBS = 126         # a pair needs at least this many shared days
SHRINK = 0.2          # weight on the average correlation (a precaution; see the note above)
SHORT_WINDOW = 63     # used only for the "are stocks moving together more lately?" line
CASH = "CASH"


def model_path() -> Path:
    return Path(os.environ.get("TREMOR_RISK_MODEL", config.DATA_DIR / "riskmodel.npz"))


def shrink_and_repair(corr: np.ndarray, shrink: float = SHRINK) -> tuple[np.ndarray, float]:
    """Returns (valid correlation matrix, average pairwise correlation before shrinkage)."""
    c = np.array(corr, float)
    n = len(c)
    off = ~np.eye(n, dtype=bool)
    avg = float(np.nanmean(c[off])) if n > 1 else 0.0
    c[np.isnan(c)] = avg                      # pairs with too little shared history
    c = (1 - shrink) * c + shrink * avg
    np.fill_diagonal(c, 1.0)
    c = (c + c.T) / 2
    vals, vecs = np.linalg.eigh(c)
    if vals.min() < 1e-8:                     # clip negative eigenvalues, then restore the unit diagonal
        c = (vecs * np.clip(vals, 1e-8, None)) @ vecs.T
        d = np.sqrt(np.diag(c))
        c = c / np.outer(d, d)
        c = (c + c.T) / 2
    np.fill_diagonal(c, 1.0)
    return c, avg


def correlation(returns: pd.DataFrame, shrink: float = SHRINK) -> tuple[pd.DataFrame, float]:
    """returns: date x ticker daily log returns, already cut to the window.
    Tickers with fewer than MIN_OBS returns are dropped."""
    keep = returns.columns[returns.notna().sum() >= MIN_OBS]
    r = returns[keep]
    raw = r.corr(min_periods=MIN_OBS).to_numpy()
    c, avg = shrink_and_repair(raw, shrink)
    return pd.DataFrame(c, index=keep, columns=keep), avg


@dataclass
class RiskModel:
    as_of: str
    tickers: list[str]
    corr: np.ndarray
    close: dict[str, float]
    names: dict[str, str]
    sectors: dict[str, str]
    kinds: dict[str, str]
    avg_corr: float               # average stock-to-stock correlation, 252 days
    avg_corr_short: float         # the same over the last 63 days

    def __post_init__(self):
        self._pos = {t: i for i, t in enumerate(self.tickers)}

    def has(self, ticker: str) -> bool:
        return ticker in self._pos

    def sub(self, tickers: list[str]) -> np.ndarray:
        """Correlation matrix for the given tickers. Cash is unrelated to everything."""
        n = len(tickers)
        out = np.eye(n)
        idx = [(i, self._pos[t]) for i, t in enumerate(tickers) if t != CASH]
        if idx:
            a = [i for i, _ in idx]
            b = [j for _, j in idx]
            out[np.ix_(a, a)] = self.corr[np.ix_(b, b)]
        return out


def build_from_frames(close: pd.DataFrame, meta: pd.DataFrame, as_of=None, universe=None) -> RiskModel:
    """close: date x ticker closing prices (completed sessions only).
    meta: index ticker, columns kind, name, sector.
    universe: tickers to include (today's S&P 500 members and the ETFs); None = all."""
    close = close.sort_index()
    if as_of is not None:
        close = close.loc[:pd.Timestamp(as_of)]      # nothing after the as-of date is ever used
    as_of = str(close.index[-1].date())
    if universe is not None:
        close = close[[t for t in close.columns if t in set(universe)]]
    ret = np.log(close / close.shift(1)).iloc[-WINDOW:]
    last = close.iloc[-1]
    # Same data-quality rule as the forecasts: drop tickers whose price barely moves
    # (more than 20% of days with exactly zero return), a sign of a dead or reused symbol.
    stale = (ret == 0).sum() > 0.2 * ret.notna().sum()
    ret = ret.loc[:, last.notna() & (last > 0) & ~stale]
    c, _ = correlation(ret)
    tickers = list(c.columns)
    kinds = meta["kind"].reindex(tickers).fillna("stock")
    stocks = [t for t in tickers if kinds[t] == "stock"] or tickers

    def avg_raw(window):
        raw = ret[stocks].iloc[-window:].corr(min_periods=min(MIN_OBS, window // 2)).to_numpy()
        off = ~np.eye(len(raw), dtype=bool)
        return float(np.nanmean(raw[off])) if len(raw) > 1 else float("nan")

    def col(name):
        return {t: ("" if pd.isna(v) else str(v)) for t, v in meta[name].reindex(tickers).items()}

    return RiskModel(as_of=as_of, tickers=tickers, corr=c.to_numpy(),
                     close={t: float(last[t]) for t in tickers}, names=col("name"), sectors=col("sector"),
                     kinds={t: str(kinds[t]) for t in tickers},
                     avg_corr=avg_raw(WINDOW), avg_corr_short=avg_raw(SHORT_WINDOW))


def build(as_of=None) -> RiskModel:
    """Build from the price database."""
    from .. import db, universe
    with db.connect() as con:
        close = db.load_field(con, "close")
        meta = pd.read_sql("SELECT ticker, kind, name, sector FROM tickers", con).set_index("ticker")
        aux = [t for t in close.columns if meta["kind"].get(t) == "aux"]
        close = close.drop(columns=aux)
        days = close["SPY"].dropna().index        # US trading days only, as in the forecasts
        if as_of is not None:
            days = days[days <= pd.Timestamp(as_of)]
        member = universe.membership_mask(con, days[-1:], close.columns).iloc[0]
    return build_from_frames(close.reindex(days), meta, universe=list(member.index[member]))


def save(model: RiskModel, path: Path | None = None) -> Path:
    path = Path(path or model_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    t = model.tickers
    np.savez_compressed(
        tmp, as_of=np.array(model.as_of), tickers=np.array(t), corr=model.corr.astype("float32"),
        close=np.array([model.close[x] for x in t]), names=np.array([model.names.get(x, "") for x in t]),
        sectors=np.array([model.sectors.get(x, "") for x in t]),
        kinds=np.array([model.kinds.get(x, "stock") for x in t]),
        avg_corr=np.array(model.avg_corr), avg_corr_short=np.array(model.avg_corr_short))
    os.replace(tmp, path)                          # readers never see a half-written file
    return path


_cache: dict = {}


def load(path: Path | None = None) -> RiskModel | None:
    """The saved model, or None if it has not been built. Re-read only when the file changes."""
    path = Path(path or model_path())
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None
    hit = _cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    with np.load(path, allow_pickle=False) as z:
        t = [str(x) for x in z["tickers"]]
        model = RiskModel(
            as_of=str(z["as_of"]), tickers=t, corr=z["corr"].astype("float64"),
            close=dict(zip(t, map(float, z["close"]))), names=dict(zip(t, map(str, z["names"]))),
            sectors=dict(zip(t, map(str, z["sectors"]))), kinds=dict(zip(t, map(str, z["kinds"]))),
            avg_corr=float(z["avg_corr"]), avg_corr_short=float(z["avg_corr_short"]))
    _cache[str(path)] = (mtime, model)
    return model


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    m = build()
    print(f"{save(m)}: {len(m.tickers)} tickers as of {m.as_of}, "
          f"average stock correlation {m.avg_corr:.2f} (1y), {m.avg_corr_short:.2f} (3m)")
