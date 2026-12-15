"""Score logged forecasts once their window has fully passed.

A forecast made at the close of day t for horizon h covers the returns of trading
days t+1 ... t+h. It is scored only when the close of day t+h is in the price data,
using the same measures as the backtest:

  realized_var  sum of squared daily log returns over the window
  inside90      did the real h-day move land inside the logged 90% range?
  qlike         the standard loss for volatility forecasts (lower is better)

If a ticker has no price for any day in the window (delisted, acquired, data gap)
the outcome is recorded as 'no_data'. It is kept and counted on the scorecard
rather than silently dropped, because dropping blow-ups would flatter the results.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from . import evaluate, ledger

log = logging.getLogger("tremor.scoring")

MIN_REALIZED = 1e-9          # same floor as evaluate.common_sample
GRACE = 3                    # extra sessions to wait for a late price before calling it 'no_data'


def due_outcomes(pending: pd.DataFrame, close: pd.DataFrame) -> pd.DataFrame:
    """pending: forecasts without outcomes (as_of, ticker, horizon, model, sigma, mult90).
    close: date x ticker closing prices, rows = completed trading sessions only."""
    days = close.index
    pos = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(days)}
    logc = np.log(close.where(close > 0))
    out = []
    for (as_of, h), grp in pending.groupby(["as_of", "horizon"]):
        i = pos.get(as_of)
        if i is None:
            log.warning("forecasts for %s cannot be scored: that date is not in the price data", as_of)
            continue
        if i + h >= len(days):
            continue                    # window not finished yet: not due
        window = logc.iloc[i:i + h + 1]
        r = window.diff().iloc[1:]
        tick = grp["ticker"].values
        have = [t for t in np.unique(tick) if t in r.columns]
        rv = (r[have] ** 2).sum(min_count=h).reindex(np.unique(tick))
        rr = r[have].sum(min_count=h).reindex(np.unique(tick))
        complete = r[have].notna().all().reindex(np.unique(tick)).fillna(False).astype(bool)
        g = grp.copy()
        g["end_date"] = days[i + h].strftime("%Y-%m-%d")
        g["realized_var"] = rv.reindex(tick).values
        g["realized_ret"] = rr.reindex(tick).values
        if not complete.all() and i + h + GRACE >= len(days):
            # some prices are missing: give the feed a few more sessions before giving up on them
            g = g[complete.reindex(tick).values]
            if g.empty:
                continue
            tick = g["ticker"].values
        ok = complete.reindex(tick).values & (g["realized_var"].values > MIN_REALIZED * h)
        g["status"] = np.where(ok, "scored", "no_data")
        var = g["sigma"].values ** 2
        g["inside90"] = np.where(ok, (np.abs(g["realized_ret"].values) <= g["mult90"].values * g["sigma"].values)
                                 .astype(float), np.nan)
        with np.errstate(invalid="ignore", divide="ignore"):
            g["qlike"] = np.where(ok, evaluate.qlike(g["realized_var"].values, var), np.nan)
        for c in ("realized_var", "realized_ret"):
            g[c] = np.where(ok, g[c].values, np.nan)
        out.append(g)
    if not out:
        return pd.DataFrame(columns=["as_of", "ticker", "horizon", "model", "end_date", "status",
                                     "realized_var", "realized_ret", "inside90", "qlike"])
    res = pd.concat(out, ignore_index=True)
    res["inside90"] = res["inside90"].map(lambda v: None if pd.isna(v) else int(v)).astype(object)
    return res


def score_pending(con, close: pd.DataFrame, now=None) -> int:
    """Find logged forecasts whose window has passed and record their outcomes."""
    pending = pd.read_sql(
        """SELECT f.as_of, f.ticker, f.horizon, f.model, f.sigma, f.mult90
           FROM forecasts f LEFT JOIN outcomes o USING (as_of, ticker, horizon, model)
           WHERE o.as_of IS NULL""", con)
    if pending.empty:
        return 0
    return ledger.append_outcomes(con, due_outcomes(pending, close), now=now)
