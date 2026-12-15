"""Scoring. All numbers here are OUT-OF-SAMPLE: each forecast was made before
the days it is scored on.

Main score: QLIKE (lower = better). It is the standard loss for volatility
forecasts because it stays fair even though "true" volatility is never observed
exactly, and it punishes UNDER-estimating risk more than over-estimating it.

Calibration: we turn each forecast into a 90% range for the h-day return and
count how often the real move landed inside. Honest target: 90%.
"""
import numpy as np
import pandas as pd
from scipy import stats

from . import config


def qlike(realized, forecast):
    x = realized / forecast
    return x - np.log(x) - 1.0


def common_sample(panel, forecasts: dict, h: int, start: str, min_realized=1e-9):
    """Rows where EVERY model has a forecast, the ticker is in the universe and
    the outcome is known. Same rows for all models = a fair comparison."""
    y = panel.target[h]
    ok = panel.mask.values & np.isfinite(y.values) & (y.values > min_realized * h)
    for f in forecasts.values():
        ok &= np.isfinite(f.values) & (f.values > 0)
    ok &= np.asarray(panel.dates >= pd.Timestamp(start))[:, None]
    return ok


def nw_tstat(d: np.ndarray, lags: int) -> float:
    """t-statistic of mean(d) with Newey-West errors (handles overlapping windows)."""
    d = d[np.isfinite(d)]
    n = len(d)
    if n < 30:
        return np.nan
    e = d - d.mean()
    var = (e @ e) / n
    for k in range(1, min(lags, n - 1) + 1):
        var += 2 * (1 - k / (lags + 1)) * (e[k:] @ e[:-k]) / n
    return float(d.mean() / np.sqrt(max(var, 1e-300) / n))


def score_table(panel, forecasts: dict, h: int, ok: np.ndarray, ref: str) -> pd.DataFrame:
    y = panel.target[h].values
    ann = np.sqrt(config.TRADING_DAYS / h) * 100         # variance over h days -> annual vol %
    rows = {}
    daily = {}
    for name, f in forecasts.items():
        fv = f.values
        ql = np.where(ok, qlike(np.where(ok, y, 1.0), np.where(ok, fv, 1.0)), np.nan)
        err = np.where(ok, (np.sqrt(np.where(ok, fv, 0)) - np.sqrt(np.where(ok, y, 0))) * ann, np.nan)
        daily[name] = np.nanmean(ql, axis=1)             # one number per day (average over tickers)
        ly, lf = np.log(y[ok]), np.log(fv[ok])
        rows[name] = {
            "qlike": np.nanmean(ql),
            "rmse_vol_pts": np.sqrt(np.nanmean(err ** 2)),
            "bias_vol_pts": np.nanmean(err),
            "log_corr": np.corrcoef(ly, lf)[0, 1],
        }
    t = pd.DataFrame(rows).T
    t["qlike_vs_" + ref + "_pct"] = (t["qlike"] / t.loc[ref, "qlike"] - 1) * 100
    t["t_vs_" + ref] = [nw_tstat(daily[m] - daily[ref], lags=2 * h) if m != ref else np.nan
                        for m in t.index]
    return t, daily


def calibrated_multiplier(z_abs: np.ndarray, ok: np.ndarray, h: int, level: float,
                          window: int = 504, step: int = 21) -> np.ndarray:
    """Walk-forward 'how many forecast-sigmas wide must the range be?'.

    On day t we may only look at outcomes that have fully happened, i.e. forecasts
    made on or before day t - h. Updated monthly from the trailing ~2 years.
    Returns one multiplier per day (NaN until enough history)."""
    n = z_abs.shape[0]
    mult = np.full(n, np.nan)
    cur = np.nan
    for t in range(n):
        if t % step == 0:
            hi = t - h                          # last forecast date whose outcome is known at t
            lo = max(0, hi - window + 1)
            if hi - lo + 1 >= 126:
                vals = z_abs[lo:hi + 1][ok[lo:hi + 1]]
                if len(vals) >= 2000:
                    cur = float(np.quantile(vals, level))
        mult[t] = cur
    return mult


def coverage_table(panel, forecasts: dict, h: int, ok: np.ndarray, levels=(0.90, 0.95)) -> pd.DataFrame:
    r = panel.fwd_ret[h].values
    rows = {}
    for name, f in forecasts.items():
        with np.errstate(invalid="ignore", divide="ignore"):
            z = np.abs(r / np.sqrt(f.values))
        z = np.where(ok, z, np.nan)
        row = {}
        for lv in levels:
            zn = stats.norm.ppf(0.5 + lv / 2)
            row[f"normal_{int(lv*100)}"] = np.nanmean(np.where(ok, z <= zn, np.nan)) * 100
            mult = calibrated_multiplier(z, ok, h, lv)
            have = ok & np.isfinite(mult)[:, None]
            inside = (z <= mult[:, None])
            row[f"calibrated_{int(lv*100)}"] = inside[have].mean() * 100
            if lv == 0.90:
                yearly = pd.Series(inside[have], index=np.repeat(panel.dates.year.values[:, None], z.shape[1], 1)[have])
                g = yearly.groupby(level=0).mean() * 100
                row["cal90_worst_year"] = f"{g.idxmin()}: {g.min():.1f}"
                row["avg_mult_90"] = np.nanmean(mult)
        rows[name] = row
    return pd.DataFrame(rows).T


def by_period(panel, forecasts, h, ok, ref):
    """QLIKE per calendar year, as % better(-)/worse(+) than the reference."""
    y = panel.target[h].values
    years = panel.dates.year.values
    out = {}
    for name, f in forecasts.items():
        ql = np.where(ok, qlike(np.where(ok, y, 1.0), np.where(ok, f.values, 1.0)), np.nan)
        s = pd.Series(np.nansum(ql, axis=1)).groupby(years).sum() / pd.Series(ok.sum(axis=1)).groupby(years).sum()
        out[name] = s
    t = pd.DataFrame(out)
    return t.div(t[ref], axis=0).sub(1).mul(100).drop(columns=ref).round(1), t
