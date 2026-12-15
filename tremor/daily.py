"""The daily job. Run once per weekday after the US market closes.

    python -m tremor.daily                 # top up prices, score, forecast, build the site
    python -m tremor.daily --skip-ingest   # use the prices already in the database
    python -m tremor.daily --site-only     # just rebuild the scorecard pages
    python -m tremor.daily --verify        # check the ledger's hash chain

Order matters: outcomes are scored first, then today's forecasts are logged, then
the site is rebuilt. Forecasts are written before the next market open, so none of
the days they predict have started yet.
"""
from __future__ import annotations

import argparse
import logging
import subprocess
from datetime import datetime

import pandas as pd

from . import config, db, features, ingest, ledger, live, scoring, sources

log = logging.getLogger("tremor.daily")


def code_version() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=config.ROOT,
                              capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def last_closed_session(days: pd.DatetimeIndex, now: datetime) -> pd.Timestamp:
    """Latest trading day in the data whose session has fully closed."""
    closed = [d for d in days[-5:] if ledger.session_closed(d.date(), now)]
    if not closed:
        raise RuntimeError("no closed session in the latest price data")
    return max(closed)


def trading_closes(end) -> pd.DataFrame:
    with db.connect() as con:
        close = db.load_field(con, "close")
    days = close["SPY"].dropna().index
    return close.reindex(days[days <= pd.Timestamp(end)])


def run(skip_ingest=False, forecast=True, site=True, processes=4, now=None, ml_kwargs=None) -> dict:
    fixed_clock = now is not None            # tests pass a fixed time
    now = now or ledger.utc_now()
    src = sources.get_source()
    summary = {}
    if not skip_ingest:
        summary["ingest"] = {k: v for k, v in ingest.run(days=10, source=src).items() if k != "no_data"}
    with db.connect() as con:
        spy_days = pd.DatetimeIndex(pd.read_sql("SELECT date FROM prices WHERE ticker='SPY' ORDER BY date",
                                                con, parse_dates=["date"])["date"])
    end = last_closed_session(spy_days, now)
    close = trading_closes(end)
    with ledger.connect() as lcon:
        summary["scored"] = scoring.score_pending(lcon, close, now=now)
        last = ledger.last_run(lcon)
        as_of = str(end.date())
        if forecast and (last is None or last[1] < as_of):
            panel = features.load_panel(config.HORIZONS, end=end)
            rows = live.forecast_latest(panel, config.HORIZONS, processes=processes, ml_kwargs=ml_kwargs)
            info = ledger.append_run(lcon, rows, method_version=live.METHOD_VERSION,
                                     data_source=src.name, code_version=code_version(),
                                     now=now if fixed_clock else ledger.utc_now())
            summary["run"] = info
            if not info["on_time"]:
                log.warning("run for %s written after the deadline %s: it is kept but excluded "
                            "from the scorecard", as_of, info["deadline"])
        elif forecast:
            summary["run"] = f"already logged for {as_of}"
        summary["chain"] = ledger.verify_chain(lcon)
        # The weekly recap (written on Fridays). Like the risk model below, a failure here
        # must never undo or block the forecast run, so it is only logged.
        try:
            from . import recap
            summary["recap"] = recap.publish_due(lcon, now=now if fixed_clock else ledger.utc_now(),
                                                 code_version=code_version())
        except Exception:
            log.exception("could not write the weekly recap; it will be retried on the next run")
    # Correlations and latest prices for the web app's portfolio figures. A failure
    # here must never undo or block the forecast run above, so it is only logged.
    try:
        from .webapp import riskmodel
        summary["riskmodel"] = str(riskmodel.save(riskmodel.build(as_of=end)))
    except Exception:
        log.exception("could not rebuild the correlation model; the web app keeps using the previous one")
    if site:
        from . import site as site_mod
        summary["site"] = str(site_mod.build())
    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-ingest", action="store_true")
    ap.add_argument("--site-only", action="store_true")
    ap.add_argument("--no-site", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--processes", type=int, default=4)
    a = ap.parse_args()
    if a.verify:
        with ledger.connect() as c:
            ok, msg = ledger.verify_chain(c)
        print(("OK: " if ok else "FAILED: ") + msg)
        raise SystemExit(0 if ok else 1)
    if a.site_only:
        from . import site as site_mod
        print(site_mod.build())
    else:
        print(run(skip_ingest=a.skip_ingest, site=not a.no_site, processes=a.processes))
