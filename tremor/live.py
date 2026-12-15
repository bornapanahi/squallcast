"""Make today's forecasts with exactly the method that was backtested.

For each stock and ETF in the universe on the latest complete trading day, and for
each horizon (5 and 21 trading days), we log five forecasts:

  naive   "the next weeks will be like the last 21 days" (historical volatility)
  garch   GARCH(1,1), the standard benchmark
  har     linear model on past volatility (learned)
  lgbm    gradient-boosted trees (learned)
  blend   equal-weight average of garch, har and lgbm (the headline forecast)

Each forecast comes with a 90% range: +/- mult90 x sigma around zero for the h-day
log return. mult90 is calibrated, as in the backtest, from how often each model's past
ranges were missed, using only forecasts whose outcomes were fully known that day.

Why log the baselines too: the scorecard must show whether the headline forecast
beats simple alternatives on live data, not just in the backtest.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from . import backtest, evaluate, models
from .features import Panel

log = logging.getLogger("tremor.live")

# Bump this whenever the forecasting method changes. The scorecard reports each
# version separately, so a new method has to earn its track record from zero.
METHOD_VERSION = "1"
MODELS = ["naive", "garch", "har", "lgbm", "blend"]
# Not logged, but the backtest's range calibration used rows where these also had a
# forecast, so they are computed to reproduce exactly the same calibration sample.
CAL_ONLY = {"hist63": lambda p, h: models.hist_vol(p, h, 63),
            "hist252": lambda p, h: models.hist_vol(p, h, 252),
            "ewma": lambda p, h: models.ewma(p, h)}
HEADLINE = "blend"
CAL_WINDOW, CAL_STEP, CAL_LEVEL = 504, 21, 0.90     # same as evaluate.calibrated_multiplier


def history_needed(horizons) -> int:
    """Rows of past forecasts needed so the range calibration has a full window."""
    return CAL_WINDOW + 2 * CAL_STEP + max(horizons) + 5


def model_forecasts(panel: Panel, horizons, processes: int = 4, ml_kwargs: dict | None = None,
                    first: int | None = None) -> dict:
    """{h: {model: date x ticker variance forecast}} for the recent rows.

    Same code paths and the same refit schedule as the backtest (GARCH refit every
    63 rows, learned models every 252 rows counted from the backtest start), so a
    live forecast equals what the backtest would have produced for that day.
    """
    n = len(panel.dates)
    first = max(first if first is not None else n - 1 - history_needed(horizons), 0)
    oos_pos = int(np.searchsorted(panel.dates, pd.Timestamp(backtest.OOS_START))) - 1
    ml_kwargs = ml_kwargs or {}
    refit = ml_kwargs.get("refit", models.ML_REFIT)
    # latest scheduled ML refit that still leaves `first` covered
    ml_start = oos_pos + max(0, (first - 1 - oos_pos) // refit) * refit if first - 1 > oos_pos else max(oos_pos, 0)
    # start one GARCH refit early so a failed fit can fall back to the previous
    # parameters, exactly as in the backtest
    g = models.garch(panel, horizons, processes=processes,
                     first_pos=max(models.GARCH_MIN, first - models.GARCH_REFIT))
    out = {}
    for h in horizons:
        f = {"naive": models.hist_vol(panel, h, 21), "garch": g[h]}
        f["har"] = models.walk_forward_ml(panel, h, "har", ml_start, **ml_kwargs)
        f["lgbm"] = models.walk_forward_ml(panel, h, "lgbm", ml_start, **ml_kwargs)
        f["blend"] = np.exp(sum(np.log(f[k]) for k in ("garch", "har", "lgbm")) / 3)
        for k, fn in CAL_ONLY.items():
            f[k] = fn(panel, h)
        out[h] = f
    return out


def range_multipliers(panel: Panel, fc: dict, h: int, t: int, max_back: int = 12) -> dict:
    """mult90 for each model as of row t, exactly as the backtest computed it:
    refreshed every 21 rows from the trailing 504 rows of forecasts whose
    outcomes were complete (forecast row <= refresh row - h). If a refresh has too
    little data, the previous refresh's value is kept, as in the backtest."""
    ok = evaluate.common_sample(panel, fc, h, backtest.OOS_START)
    r = panel.fwd_ret[h].values
    out = {}
    for m in MODELS:
        f = fc[m].values
        out[m] = np.nan
        t0 = t - t % CAL_STEP
        for _ in range(max_back):
            hi = t0 - h
            lo = max(0, hi - CAL_WINDOW + 1)
            if hi - lo + 1 >= 126:
                with np.errstate(invalid="ignore", divide="ignore"):
                    z = np.abs(r[lo:hi + 1] / np.sqrt(f[lo:hi + 1]))
                vals = z[ok[lo:hi + 1]]
                if len(vals) >= 2000:
                    out[m] = float(np.quantile(vals, CAL_LEVEL))
                    break
            t0 -= CAL_STEP
    return out


def todays_rows(panel: Panel, fc: dict, horizons) -> pd.DataFrame:
    """One row per (ticker, horizon, model) for the last row of the panel.

    A ticker is included only if every model has a forecast for it, so the
    scorecard always compares models on the same set of forecasts."""
    t = len(panel.dates) - 1
    as_of = str(panel.dates[t].date())
    in_universe = panel.mask.values[t]
    rows = []
    for h in horizons:
        mult = range_multipliers(panel, fc[h], h, t)
        if not all(np.isfinite(v) and v > 0 for v in mult.values()):
            raise RuntimeError(f"not enough scored history to calibrate the h={h} ranges: {mult}")
        have = in_universe.copy()
        for f in (fc[h][m] for m in MODELS):
            v = f.values[t]
            have &= np.isfinite(v) & (v > 0)
        for m in MODELS:
            sig = np.sqrt(fc[h][m].values[t][have])
            rows.append(pd.DataFrame({"as_of": as_of, "ticker": np.asarray(panel.tickers)[have],
                                      "horizon": h, "model": m, "sigma": sig, "mult90": mult[m]}))
        log.info("h=%d: %d tickers forecast, %d in universe skipped (missing model output)",
                 h, int(have.sum()), int(in_universe.sum() - have.sum()))
    return pd.concat(rows, ignore_index=True)


def forecast_latest(panel: Panel, horizons, processes: int = 4, ml_kwargs: dict | None = None) -> pd.DataFrame:
    fc = model_forecasts(panel, horizons, processes=processes, ml_kwargs=ml_kwargs)
    return todays_rows(panel, fc, horizons)
