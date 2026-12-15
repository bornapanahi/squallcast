"""The forecast ledger: an append-only, timestamped record of every live forecast.

This file is the track record behind the public scorecard, so it follows three rules:

1. Forecasts are written BEFORE their outcome can be known. Each daily run records
   the UTC time it was written and the deadline it had to beat: the next market
   open after the last close it used. Runs written after the deadline are kept
   (we never delete) but marked late and left out of the scorecard.
2. Nothing is ever changed or deleted. SQLite triggers reject UPDATE and DELETE on
   every table, so a mistake has to be fixed by adding a note, not by rewriting history.
3. Every run is chained to the one before it with a SHA-256 hash of its contents.
   Editing any old forecast changes its hash and breaks the chain, which
   `verify_chain` (and anyone with the public CSV) can detect.

Outcomes are written once per forecast, after the forecast horizon has passed.
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import config

GENESIS = "0" * 64
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id         INTEGER PRIMARY KEY,
    as_of          TEXT NOT NULL UNIQUE,   -- market date of the last close used (one run per day)
    created_at     TEXT NOT NULL,          -- UTC time the forecasts were written
    deadline       TEXT NOT NULL,          -- UTC time of the next market open after as_of
    on_time        INTEGER NOT NULL,       -- 1 if created_at < deadline
    method_version TEXT NOT NULL,          -- bumps whenever the forecasting method changes
    data_source    TEXT NOT NULL,
    code_version   TEXT NOT NULL,
    n_forecasts    INTEGER NOT NULL,
    payload_sha256 TEXT NOT NULL,          -- hash of this run's forecasts (canonical CSV)
    prev_hash      TEXT NOT NULL,          -- run_hash of the previous run
    run_hash       TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS forecasts (
    as_of    TEXT NOT NULL,
    ticker   TEXT NOT NULL,
    horizon  INTEGER NOT NULL,             -- trading days ahead (5 or 21)
    model    TEXT NOT NULL,
    sigma    REAL NOT NULL,                -- expected size (std dev) of the h-day log return
    mult90   REAL NOT NULL,                -- 90% range half-width, in sigmas
    run_id   INTEGER NOT NULL REFERENCES runs(run_id),
    PRIMARY KEY (as_of, ticker, horizon, model)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS outcomes (
    as_of        TEXT NOT NULL,
    ticker       TEXT NOT NULL,
    horizon      INTEGER NOT NULL,
    model        TEXT NOT NULL,
    scored_at    TEXT NOT NULL,            -- UTC time the outcome was recorded
    end_date     TEXT NOT NULL,            -- last trading day of the forecast window
    status       TEXT NOT NULL,            -- 'scored' or 'no_data' (e.g. delisted, data gap)
    realized_var REAL,                     -- sum of squared daily log returns over the window
    realized_ret REAL,                     -- log return over the window
    inside90     INTEGER,                  -- 1 if the real move landed inside the 90% range
    qlike        REAL,
    PRIMARY KEY (as_of, ticker, horizon, model),
    FOREIGN KEY (as_of, ticker, horizon, model) REFERENCES forecasts(as_of, ticker, horizon, model)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notes (
    note_id    INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    text       TEXT NOT NULL               -- public corrections and incidents, in plain English
);
"""
_TRIGGERS = "".join(
    f"""
CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t}
BEGIN SELECT RAISE(ABORT, 'ledger is append-only: {t} rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t}
BEGIN SELECT RAISE(ABORT, 'ledger is append-only: {t} rows cannot be deleted'); END;
""" for t in ("runs", "forecasts", "outcomes", "notes"))


class LedgerError(RuntimeError):
    pass


@contextmanager
def connect(path: Path | None = None):
    path = Path(path or config.LEDGER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA + _TRIGGERS)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ------------------------------------------------------------------ timing


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def deadline_for(as_of: str | date) -> datetime:
    """The next market open (9:30 New York time) after `as_of`, in UTC.

    We use the next weekday and ignore holidays. On a holiday that makes the
    deadline earlier than the real next open, never later, so it errs on the strict side.
    """
    d = pd.Timestamp(as_of).date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return datetime.combine(d, time(9, 30), ZoneInfo(config.MARKET_TZ)).astimezone(timezone.utc)


def session_closed(day: str | date, now: datetime) -> bool:
    """True once the regular session of `day` has closed (16:00 New York plus a
    15 minute buffer for the closing print). Bars for a day that has not closed
    are partial and must never be used as a 'close'."""
    close = datetime.combine(pd.Timestamp(day).date(), time(16, 15), ZoneInfo(config.MARKET_TZ))
    return now >= close


# ------------------------------------------------------------------ hashing


def _payload(rows: pd.DataFrame) -> bytes:
    """Canonical text of a run's forecasts: sorted, fixed precision."""
    r = rows.sort_values(["ticker", "horizon", "model"])
    lines = [f"{a}|{t}|{int(h)}|{m}|{s:.10e}|{k:.6f}"
             for a, t, h, m, s, k in r[["as_of", "ticker", "horizon", "model", "sigma", "mult90"]]
             .itertuples(index=False, name=None)]
    return "\n".join(lines).encode()


def _run_hash(prev_hash, as_of, created_at, deadline, on_time, method_version, data_source,
              code_version, payload_sha):
    msg = "|".join([prev_hash, as_of, created_at, deadline, str(int(on_time)), method_version,
                    data_source, code_version, payload_sha])
    return hashlib.sha256(msg.encode()).hexdigest()


# ------------------------------------------------------------------ writing


def last_run(con):
    return con.execute("SELECT run_id, as_of, run_hash FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()


def append_run(con, rows: pd.DataFrame, *, method_version: str, data_source: str,
               code_version: str, now: datetime | None = None) -> dict:
    """Write one day's forecasts as a single all-or-nothing transaction.

    rows: columns as_of, ticker, horizon, model, sigma, mult90 (one as_of only).
    """
    now = now or utc_now()
    need = {"as_of", "ticker", "horizon", "model", "sigma", "mult90"}
    if missing := need - set(rows.columns):
        raise LedgerError(f"missing columns {missing}")
    if rows.empty:
        raise LedgerError("refusing to log an empty run")
    as_ofs = rows["as_of"].unique()
    if len(as_ofs) != 1:
        raise LedgerError("a run must cover exactly one as_of date")
    as_of = str(as_ofs[0])
    if not (np.isfinite(rows[["sigma", "mult90"]].to_numpy(float)).all()
            and (rows["sigma"] > 0).all() and (rows["mult90"] > 0).all()):
        raise LedgerError("sigma and mult90 must be positive and finite")
    prev = last_run(con)
    if prev and as_of <= prev[1]:
        raise LedgerError(f"as_of {as_of} is not after the last logged run ({prev[1]})")
    if not session_closed(as_of, now):
        raise LedgerError(f"the {as_of} session has not closed yet; its prices are partial")

    deadline = deadline_for(as_of)
    created_at = iso(now)
    payload_sha = hashlib.sha256(_payload(rows)).hexdigest()
    prev_hash = prev[2] if prev else GENESIS
    on_time = int(now < deadline)
    run_hash = _run_hash(prev_hash, as_of, created_at, iso(deadline), on_time, method_version,
                         data_source, code_version, payload_sha)
    cur = con.execute(
        "INSERT INTO runs (as_of, created_at, deadline, on_time, method_version, data_source,"
        " code_version, n_forecasts, payload_sha256, prev_hash, run_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (as_of, created_at, iso(deadline), on_time, method_version, data_source,
         code_version, len(rows), payload_sha, prev_hash, run_hash))
    run_id = cur.lastrowid
    con.executemany(
        "INSERT INTO forecasts (as_of, ticker, horizon, model, sigma, mult90, run_id) VALUES (?,?,?,?,?,?,?)",
        [(as_of, t, int(h), m, float(s), float(k), run_id)
         for t, h, m, s, k in rows[["ticker", "horizon", "model", "sigma", "mult90"]]
         .itertuples(index=False, name=None)])
    con.commit()
    return dict(run_id=run_id, as_of=as_of, created_at=created_at, deadline=iso(deadline),
                on_time=now < deadline, n_forecasts=len(rows), run_hash=run_hash)


def append_outcomes(con, rows: pd.DataFrame, now: datetime | None = None) -> int:
    """rows: as_of, ticker, horizon, model, end_date, status, realized_var,
    realized_ret, inside90, qlike. Each forecast can be scored only once."""
    if rows.empty:
        return 0
    scored_at = iso(now or utc_now())
    cols = ["as_of", "ticker", "horizon", "model", "end_date", "status",
            "realized_var", "realized_ret", "inside90", "qlike"]

    def clean(v):
        return None if (v is None or (isinstance(v, float) and v != v)) else v
    con.executemany(
        "INSERT INTO outcomes (as_of, ticker, horizon, model, end_date, status, realized_var,"
        " realized_ret, inside90, qlike, scored_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [tuple(clean(v) for v in r) + (scored_at,) for r in rows[cols].itertuples(index=False, name=None)])
    con.commit()
    return len(rows)


def add_note(con, text: str, now: datetime | None = None) -> None:
    con.execute("INSERT INTO notes (created_at, text) VALUES (?, ?)", (iso(now or utc_now()), text))
    con.commit()


# ------------------------------------------------------------------ reading


def read_forecasts(con, on_time_only: bool = True) -> pd.DataFrame:
    """Every forecast joined to its outcome (outcome columns are empty until scored)."""
    q = """
    SELECT f.as_of, f.ticker, f.horizon, f.model, f.sigma, f.mult90, f.run_id,
           r.created_at, r.on_time, r.method_version,
           o.end_date, o.status, o.realized_var, o.realized_ret, o.inside90, o.qlike, o.scored_at
    FROM forecasts f JOIN runs r USING (run_id)
    LEFT JOIN outcomes o USING (as_of, ticker, horizon, model)
    """ + ("WHERE r.on_time = 1" if on_time_only else "")
    return pd.read_sql(q, con)


def read_runs(con) -> pd.DataFrame:
    return pd.read_sql("SELECT * FROM runs ORDER BY run_id", con)


def read_notes(con) -> pd.DataFrame:
    return pd.read_sql("SELECT * FROM notes ORDER BY note_id", con)


def verify_chain(con) -> tuple[bool, str]:
    """Recompute every hash from the stored forecasts. Returns (ok, message)."""
    prev = GENESIS
    runs = read_runs(con)
    for r in runs.itertuples(index=False):
        rows = pd.read_sql("SELECT as_of, ticker, horizon, model, sigma, mult90 FROM forecasts WHERE run_id = ?",
                           con, params=(r.run_id,))
        if len(rows) != r.n_forecasts:
            return False, f"run {r.run_id} ({r.as_of}): {len(rows)} forecasts stored, {r.n_forecasts} recorded"
        sha = hashlib.sha256(_payload(rows)).hexdigest()
        if sha != r.payload_sha256:
            return False, f"run {r.run_id} ({r.as_of}): forecasts do not match their recorded hash"
        if r.prev_hash != prev:
            return False, f"run {r.run_id} ({r.as_of}): chain broken (previous hash mismatch)"
        deadline = iso(deadline_for(r.as_of))
        on_time = int(pd.Timestamp(r.created_at) < pd.Timestamp(deadline))
        if r.deadline != deadline or int(r.on_time) != on_time:
            return False, f"run {r.run_id} ({r.as_of}): deadline or on-time flag does not match its timestamps"
        h = _run_hash(prev, r.as_of, r.created_at, deadline, on_time, r.method_version, r.data_source,
                      r.code_version, sha)
        if h != r.run_hash:
            return False, f"run {r.run_id} ({r.as_of}): run hash mismatch"
        prev = h
    return True, f"{len(runs)} runs verified"
