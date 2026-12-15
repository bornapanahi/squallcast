"""Run the full walk-forward backtest and write a report.

    python -m tremor.backtest
"""
import argparse
import json
import logging
import time

import numpy as np
import pandas as pd

from . import config, evaluate, features, models

log = logging.getLogger("tremor.backtest")
OOS_START = "2008-01-01"        # everything scored is after this date


def make_forecasts(panel, horizons, oos_start=OOS_START, processes=4, with_ml=True) -> dict:
    start_pos = int(np.searchsorted(panel.dates, pd.Timestamp(oos_start))) - 1
    out = {h: {} for h in horizons}
    t0 = time.time()
    for h in horizons:
        out[h]["hist21"] = models.hist_vol(panel, h, 21)
        out[h]["hist63"] = models.hist_vol(panel, h, 63)
        out[h]["hist252"] = models.hist_vol(panel, h, 252)
        out[h]["ewma"] = models.ewma(panel, h)
    log.info("simple baselines done (%.0fs)", time.time() - t0)
    g = models.garch(panel, horizons, processes=processes)
    for h in horizons:
        out[h]["garch"] = g[h]
    log.info("garch done (%.0fs)", time.time() - t0)
    if with_ml:
        for h in horizons:
            out[h]["har"] = models.walk_forward_ml(panel, h, "har", start_pos)
            out[h]["lgbm"] = models.walk_forward_ml(panel, h, "lgbm", start_pos)
            # simple blend: average the three in log space. Nothing is fitted, so nothing can leak.
            trio = [np.log(out[h][k]) for k in ("garch", "har", "lgbm")]
            out[h]["blend"] = np.exp(sum(trio) / 3)
            log.info("ml h=%d done (%.0fs)", h, time.time() - t0)
    return out


def run(horizons=None, processes=4, save=True, reuse=False) -> dict:
    """reuse=True re-scores forecasts saved by an earlier run (fast, no refitting)."""
    horizons = horizons or config.HORIZONS
    panel = features.load_panel(horizons)
    log.info("panel: %d days x %d tickers, %s to %s", *panel.ret.shape,
             panel.dates[0].date(), panel.dates[-1].date())
    config.REPORT_DIR.mkdir(exist_ok=True)
    if reuse:
        fc = {h: {f.stem.split("_", 2)[2]: pd.read_parquet(f).astype("float64")
                  for f in sorted(config.REPORT_DIR.glob(f"forecast_h{h}_*.parquet"))}
              for h in horizons}
        save_fc = False
    else:
        fc = make_forecasts(panel, horizons, processes=processes)
        save_fc = save
    if save_fc:
        for h in horizons:
            for name, f in fc[h].items():
                f.astype("float32").to_parquet(config.REPORT_DIR / f"forecast_h{h}_{name}.parquet")
    results = {}
    for h in horizons:
        ok = evaluate.common_sample(panel, fc[h], h, OOS_START)
        table, _ = evaluate.score_table(panel, fc[h], h, ok, ref="garch")
        cov = evaluate.coverage_table(panel, fc[h], h, ok)
        rel, _ = evaluate.by_period(panel, fc[h], h, ok, ref="garch")
        etf = ok & panel.is_etf.values[None, :]
        stk = ok & ~panel.is_etf.values[None, :]
        t_etf, _ = evaluate.score_table(panel, fc[h], h, etf, ref="garch")
        t_stk, _ = evaluate.score_table(panel, fc[h], h, stk, ref="garch")
        results[h] = dict(n_obs=int(ok.sum()), n_days=int(ok.any(axis=1).sum()),
                          n_tickers=int(ok.any(axis=0).sum()),
                          scores=table, coverage=cov, by_year=rel,
                          scores_etf=t_etf, scores_stock=t_stk)
    if save:
        with open(config.REPORT_DIR / "backtest_results.json", "w") as fh:
            json.dump({str(h): {k: (v.reset_index().to_dict("records") if hasattr(v, "to_dict") else v)
                                for k, v in r.items()} for h, r in results.items()},
                      fh, indent=1, default=str)
    return results


def show(results):
    pd.set_option("display.width", 200)
    for h, r in results.items():
        print(f"\n===== horizon {h} days | {r['n_obs']:,} forecasts, {r['n_days']} days, {r['n_tickers']} tickers =====")
        print(r["scores"].round(3).to_string())
        print("\n-- 90%/95% range coverage (% of real moves inside the range) --")
        print(r["coverage"].to_string(float_format=lambda x: f"{x:.2f}"))
        print("\n-- QLIKE % vs garch by year (negative = better than garch) --")
        print(r["by_year"].to_string())
        print("\n-- ETFs only --");   print(r["scores_etf"].round(3).to_string())
        print("\n-- stocks only --"); print(r["scores_stock"].round(3).to_string())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--processes", type=int, default=4)
    ap.add_argument("--reuse", action="store_true", help="re-score saved forecasts")
    a = ap.parse_args()
    show(run(processes=a.processes, reuse=a.reuse))
