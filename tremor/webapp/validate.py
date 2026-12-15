"""Check the portfolio risk method on history, walk-forward, with random portfolios.

    python -m tremor.backtest                 # first: writes the per-ticker forecasts
    python -m tremor.webapp.validate          # then: writes reports/portfolio_validation.{json,txt}

The scorecard and backtest test forecasts for single tickers. The web app adds a
step: combining them into one portfolio figure using correlations. This script
tests that step the same honest way as the rest of the project:

- On each test date we only use what was known that day: the walk-forward
  forecasts made that day, correlations from the previous 252 trading days, and
  the 90% range multiplier calibrated from outcomes that were already complete.
- We draw random portfolios (5, 10 and 20 holdings, equal and uneven weights),
  then compare the estimate with what the portfolio actually did over the
  following 5 or 21 trading days. Test dates do not overlap.
- Four ways of combining are compared: "together" (weighted average of the
  holdings' volatilities, i.e. correlation 1), "unrelated" (correlation 0),
  plain measured correlation, and correlation with shrinkage (what the app uses).

Limits: random portfolios are not real people's portfolios (those are usually
more concentrated in a few sectors); holdings are drawn only from tickers with
complete prices over the following window, which slightly flatters every
method; and the price data has the survivorship gaps described in the README.
"""
from __future__ import annotations

import argparse
import json
import logging

import numpy as np
import pandas as pd

from .. import backtest, config, evaluate, features
from . import riskmodel

log = logging.getLogger("tremor.validate")
SIZES = (5, 10, 20)
SHRINKS = (0.0, 0.2, 0.4)
NORMAL_90 = 1.6449


def _load_forecasts(h: int, columns, index) -> dict:
    out = {}
    for f in sorted(config.REPORT_DIR.glob(f"forecast_h{h}_*.parquet")):
        out[f.stem.split("_", 2)[2]] = pd.read_parquet(f).astype("float64").reindex(index=index, columns=columns)
    if "blend" not in out:
        raise SystemExit("no saved forecasts found: run `python -m tremor.backtest` first")
    return out


def simulate(panel, fc: dict, h: int, per_size: int = 40, seed: int = 0) -> pd.DataFrame:
    """One row per (date, portfolio, method)."""
    rng = np.random.default_rng(seed + h)
    ret = panel.ret.to_numpy()
    blend = fc["blend"].to_numpy()
    ok = evaluate.common_sample(panel, fc, h, backtest.OOS_START)
    with np.errstate(invalid="ignore", divide="ignore"):
        z = np.abs(panel.fwd_ret[h].to_numpy() / np.sqrt(blend))
    mult = evaluate.calibrated_multiplier(np.where(ok, z, np.nan), ok, h, 0.90)
    mask = panel.mask.to_numpy()
    start = int(np.searchsorted(panel.dates, pd.Timestamp(backtest.OOS_START)))
    rows = []
    for t in range(max(start, riskmodel.WINDOW), len(ret) - h, h):
        if not np.isfinite(mult[t]):
            continue
        future = ret[t + 1:t + h + 1]
        elig = mask[t] & np.isfinite(blend[t]) & (blend[t] > 0) & np.isfinite(future).all(axis=0)
        win = pd.DataFrame(ret[t - riskmodel.WINDOW + 1:t + 1][:, elig])     # returns up to day t only
        enough = (win.notna().sum() >= riskmodel.MIN_OBS).to_numpy()
        idx = np.flatnonzero(elig)[enough]
        if len(idx) < max(SIZES) * 2:
            continue
        raw = win.loc[:, enough].corr(min_periods=riskmodel.MIN_OBS).to_numpy()
        sig = np.sqrt(blend[t, idx])
        simple = np.expm1(future[:, idx])
        weights, sizes = [], []
        for k in SIZES:
            for j in range(per_size):
                w = np.zeros(len(idx))
                pick = rng.choice(len(idx), size=k, replace=False)
                w[pick] = 1 / k if j % 2 == 0 else rng.dirichlet(np.ones(k))
                weights.append(w)
                sizes.append(k)
        W = np.array(weights)
        port_daily = np.log1p(simple @ W.T)                       # h x P daily portfolio log returns
        realized_var = (port_daily ** 2).sum(axis=0)
        realized_ret = port_daily.sum(axis=0)
        ws = W * sig
        est = {"together": ws.sum(axis=1) ** 2, "unrelated": (ws ** 2).sum(axis=1)}
        for s in SHRINKS:
            c, _ = riskmodel.shrink_and_repair(raw, s)
            est[f"corr_shrink_{s:.1f}"] = np.einsum("pi,ij,pj->p", ws, c, ws)
        for name, var in est.items():
            rows.append(pd.DataFrame({"date": panel.dates[t], "size": sizes, "method": name, "forecast_var": var,
                                      "realized_var": realized_var, "realized_ret": realized_ret,
                                      "mult": mult[t]}))
    return pd.concat(rows, ignore_index=True)


def summarise(sim: pd.DataFrame, h: int) -> dict:
    sim = sim[sim["realized_var"] > 1e-9 * h].copy()
    sim["qlike"] = evaluate.qlike(sim["realized_var"], sim["forecast_var"])
    zabs = sim["realized_ret"].abs() / np.sqrt(sim["forecast_var"])
    sim["inside_cal"] = zabs <= sim["mult"]
    sim["inside_normal"] = zabs <= NORMAL_90
    sim["year"] = pd.DatetimeIndex(sim["date"]).year
    ref = sim[sim["method"] == "together"].groupby("date")["qlike"].mean()
    methods = {}
    for m, g in sim.groupby("method"):
        daily = g.groupby("date")["qlike"].mean()
        by_year = g.groupby("year")["inside_cal"].mean() * 100
        methods[m] = dict(
            qlike=float(g["qlike"].mean()),
            qlike_vs_together_pct=float((g["qlike"].mean() / sim[sim["method"] == "together"]["qlike"].mean() - 1) * 100),
            t_vs_together=(float(evaluate.nw_tstat((daily - ref).to_numpy(), lags=2)) if m != "together" else None),
            realized_over_forecast_var=float(g["realized_var"].mean() / g["forecast_var"].mean()),
            coverage90_calibrated=float(g["inside_cal"].mean() * 100),
            coverage90_normal=float(g["inside_normal"].mean() * 100),
            coverage90_by_size={int(k): float(v["inside_cal"].mean() * 100) for k, v in g.groupby("size")},
            coverage90_worst_year=f"{int(by_year.idxmin())}: {by_year.min():.1f}",
            coverage90_by_year={int(k): round(float(v), 1) for k, v in by_year.items()})
    return dict(horizon=h, n_dates=int(sim["date"].nunique()),
                n_portfolios=int(len(sim) / sim["method"].nunique()),
                first=str(sim["date"].min().date()), last=str(sim["date"].max().date()), methods=methods)


def report(results: dict) -> str:
    lines = ["Portfolio risk method: walk-forward check on random portfolios", ""]
    for h, r in results.items():
        lines += [f"== horizon {h} trading days: {r['n_portfolios']:,} portfolios on {r['n_dates']} "
                  f"non-overlapping dates, {r['first']} to {r['last']} ==",
                  f"{'method':<20}{'QLIKE':>8}{'vs together':>13}{'t':>7}{'real/fcst var':>15}"
                  f"{'cov90 cal':>11}{'cov90 normal':>14}  worst year"]
        for m, s in r["methods"].items():
            t = "" if s["t_vs_together"] is None else f"{s['t_vs_together']:.1f}"
            lines.append(f"{m:<20}{s['qlike']:>8.3f}{s['qlike_vs_together_pct']:>12.1f}%{t:>7}"
                         f"{s['realized_over_forecast_var']:>15.2f}{s['coverage90_calibrated']:>10.1f}%"
                         f"{s['coverage90_normal']:>13.1f}%  {s['coverage90_worst_year']}")
        lines.append("")
    lines += ["QLIKE: lower is better. 'real/fcst var' near 1.00 means the size of swings was about right;",
              "above 1 means risk was under-estimated. 'cov90' is how often the real move landed inside the",
              "90% range (target 90): 'cal' uses the same calibrated width as single tickers, 'normal' uses 1.645 sigma."]
    return "\n".join(lines)


def run(per_size: int = 40, horizons=None) -> dict:
    horizons = horizons or config.HORIZONS
    panel = features.load_panel(horizons)
    results = {}
    for h in horizons:
        fc = _load_forecasts(h, panel.tickers, panel.dates)
        results[h] = summarise(simulate(panel, fc, h, per_size=per_size), h)
        log.info("h=%d done", h)
    config.REPORT_DIR.mkdir(exist_ok=True)
    (config.REPORT_DIR / "portfolio_validation.json").write_text(json.dumps(
        dict(window=riskmodel.WINDOW, min_obs=riskmodel.MIN_OBS, app_shrink=riskmodel.SHRINK,
             sizes=SIZES, per_size=per_size, results={str(h): r for h, r in results.items()}), indent=1))
    text = report(results)
    (config.REPORT_DIR / "portfolio_validation.txt").write_text(text + "\n")
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-size", type=int, default=40)
    print(report(run(per_size=ap.parse_args().per_size)))
