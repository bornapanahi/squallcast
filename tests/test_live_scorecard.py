"""Tests for the live pipeline: ledger, scoring, daily job and scorecard site.

The promises being tested:
- the ledger cannot be edited or deleted, and tampering is detectable;
- forecasts are only written for closed sessions, and late ones are marked;
- an outcome is recorded only once its whole window has passed;
- a live forecast equals what the walk-forward backtest produces for that day;
- the public pages have SEO basics, disclaimers and no advice wording.
"""
import re
import sqlite3
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from tremor import config, db, evaluate, features, ledger, live, models, scoring, sources

H = [5, 21]
ML = dict(refit=126, min_train=200, train_step=1, lgbm_params={"min_data_in_leaf": 20, "num_threads": 1})


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def fake_long(n_days=1300, n_tick=12, seed=3):
    """Synthetic prices with volatility clustering, as long rows."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2014-01-01", periods=n_days)
    cols = [f"T{i}" for i in range(n_tick - 1)] + ["SPY"]
    var = np.full(n_tick, 1e-4)
    rets = np.zeros((n_days, n_tick))
    for t in range(n_days):
        rets[t] = rng.standard_normal(n_tick) * np.sqrt(var)
        var = 2e-6 + 0.08 * rets[t] ** 2 + 0.90 * var
    close = 100 * np.exp(rets.cumsum(0))
    open_ = np.vstack([np.full(n_tick, 100.0), close[:-1]]) * np.exp(rng.normal(0, 0.003, close.shape))
    high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, 0.004, close.shape)))
    low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, 0.004, close.shape)))
    vol = rng.lognormal(13, 0.3, close.shape)
    frames = []
    for j, t in enumerate(cols):
        frames.append(pd.DataFrame({"ticker": t, "date": dates.strftime("%Y-%m-%d"), "open": open_[:, j],
                                    "high": high[:, j], "low": low[:, j], "close": close[:, j],
                                    "volume": vol[:, j]}))
    return pd.concat(frames, ignore_index=True), dates


def panel_from(long, end=None):
    w = {k: long.pivot(index="date", columns="ticker", values=k) for k in ("close", "open", "high", "low", "volume")}
    for k in w:
        w[k].index = pd.to_datetime(w[k].index)
        if end is not None:
            w[k] = w[k].loc[:end]
    mask = pd.DataFrame(True, index=w["close"].index, columns=w["close"].columns)
    is_etf = pd.Series(False, index=w["close"].columns)
    return features.build_panel(w["close"], w["open"], w["high"], w["low"], w["volume"], mask, is_etf, horizons=H)


def toy_rows(as_of="2026-12-11", tickers=("AAA", "BBB")):
    return pd.DataFrame([dict(as_of=as_of, ticker=t, horizon=h, model=m, sigma=0.02 * (1 + i), mult90=1.6)
                         for i, t in enumerate(tickers) for h in H for m in ("garch", "blend")])


# ------------------------------------------------------------------ ledger


def test_deadline_is_next_market_open():
    # Friday close -> Monday 9:30 New York (14:30 UTC in winter, 13:30 UTC in summer)
    assert ledger.deadline_for("2026-12-11") == utc(2026, 12, 14, 14, 30)
    assert ledger.deadline_for("2026-07-10") == utc(2026, 7, 13, 13, 30)
    assert ledger.deadline_for("2026-12-14") == utc(2026, 12, 15, 14, 30)


def test_ledger_is_append_only(tmp_path):
    with ledger.connect(tmp_path / "l.sqlite") as con:
        ledger.append_run(con, toy_rows(), method_version="1", data_source="test", code_version="x",
                          now=utc(2026, 12, 12, 1))
        for sql in ("UPDATE forecasts SET sigma = 1", "DELETE FROM forecasts",
                    "UPDATE runs SET on_time = 1", "DELETE FROM runs"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                con.execute(sql)
        n = con.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0]
    assert n == len(toy_rows())


def test_refuses_partial_session_and_rewrites(tmp_path):
    with ledger.connect(tmp_path / "l.sqlite") as con:
        with pytest.raises(ledger.LedgerError, match="has not closed"):   # 3pm New York on the same day
            ledger.append_run(con, toy_rows(), method_version="1", data_source="t", code_version="x",
                              now=utc(2026, 12, 11, 20, 0))
        ledger.append_run(con, toy_rows(), method_version="1", data_source="t", code_version="x",
                          now=utc(2026, 12, 11, 22, 0))
        with pytest.raises(ledger.LedgerError, match="not after"):        # same day again
            ledger.append_run(con, toy_rows(), method_version="1", data_source="t", code_version="x",
                              now=utc(2026, 12, 11, 23, 0))


def test_late_runs_are_kept_but_flagged_and_excluded(tmp_path):
    with ledger.connect(tmp_path / "l.sqlite") as con:
        info = ledger.append_run(con, toy_rows("2026-12-11"), method_version="1", data_source="t",
                                 code_version="x", now=utc(2026, 12, 14, 15, 0))   # after Monday's open
        assert info["on_time"] is False
        assert ledger.read_forecasts(con, on_time_only=True).empty
        assert len(ledger.read_forecasts(con, on_time_only=False)) == len(toy_rows())


def test_hash_chain_detects_tampering(tmp_path):
    path = tmp_path / "l.sqlite"
    with ledger.connect(path) as con:
        for d, now in (("2026-12-10", utc(2026, 12, 10, 22)), ("2026-12-11", utc(2026, 12, 11, 22))):
            ledger.append_run(con, toy_rows(d), method_version="1", data_source="t", code_version="x", now=now)
        assert ledger.verify_chain(con)[0]
    raw = sqlite3.connect(path)                    # an attacker with file access drops the guard...
    raw.execute("DROP TRIGGER forecasts_no_update")
    raw.execute("UPDATE forecasts SET sigma = sigma * 0.9 WHERE as_of = '2026-12-10' AND ticker = 'AAA'")
    raw.commit(); raw.close()
    with ledger.connect(path) as con:
        ok, msg = ledger.verify_chain(con)          # ...but the edit is caught
    assert not ok and "2026-12-10" in msg


def test_chain_catches_flipped_late_flag_and_needs_triggers_dropped(tmp_path):
    path = tmp_path / "l.sqlite"
    with ledger.connect(path) as con:
        ledger.append_run(con, toy_rows("2026-12-11"), method_version="1", data_source="t", code_version="x",
                          now=utc(2026, 12, 14, 15, 0))                       # late
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER runs_no_update")
    raw.execute("UPDATE runs SET on_time = 1")
    raw.commit(); raw.close()
    with ledger.connect(path) as con:
        ok, msg = ledger.verify_chain(con)
    assert not ok and "on-time" in msg


def test_rejects_non_finite_forecasts(tmp_path):
    rows = toy_rows(); rows.loc[0, "sigma"] = np.inf
    with ledger.connect(tmp_path / "l.sqlite") as con, pytest.raises(ledger.LedgerError):
        ledger.append_run(con, rows, method_version="1", data_source="t", code_version="x",
                          now=utc(2026, 12, 11, 22))


def test_topup_redownloads_history_after_a_split(tmp_path, monkeypatch):
    from tremor import ingest, universe
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "p.sqlite")
    monkeypatch.setattr(universe, "refresh", lambda con: {})
    dates = pd.bdate_range("2026-11-02", periods=30).strftime("%Y-%m-%d")
    before = pd.DataFrame({"ticker": "X", "date": dates[:25], "open": 100.0, "high": 101.0, "low": 99.0,
                           "close": 100.0, "volume": 1e6})
    with db.connect() as con:
        con.execute("INSERT INTO tickers VALUES ('X', 'stock', NULL, NULL)")
        db.upsert_prices(con, before)
    after = pd.DataFrame({"ticker": "X", "date": dates, "open": 50.0, "high": 50.5, "low": 49.5,
                          "close": 50.0, "volume": 2e6})                          # vendor halved history (2:1 split)
    src = sources.FrameSource(after)
    s = ingest.run(days=10, source=src)
    assert s["re_adjusted"] == ["X"]
    with db.connect() as con:
        c = db.load_field(con, "close")["X"]
    assert (c == 50.0).all()                                                       # no fake -69% day at the seam


# ------------------------------------------------------------------ scoring


def test_scored_only_after_window_and_matches_definition():
    days = pd.bdate_range("2026-01-05", periods=30)
    rng = np.random.default_rng(0)
    close = pd.DataFrame(100 * np.exp(rng.normal(0, 0.01, (30, 3)).cumsum(0)), index=days, columns=["A", "B", "C"])
    close.iloc[12, 2] = np.nan                     # C has a gap inside the window
    as_of = days[8].strftime("%Y-%m-%d")
    pending = pd.DataFrame([dict(as_of=as_of, ticker=t, horizon=5, model="blend", sigma=0.02, mult90=1.6)
                            for t in "ABC"])
    assert scoring.due_outcomes(pending, close.iloc[:13]).empty      # only 4 days after as_of: not due
    early = scoring.due_outcomes(pending, close.iloc[:14])
    assert set(early["ticker"]) == {"A", "B"}                        # C's gap may still be filled: wait
    out = scoring.due_outcomes(pending, close.iloc[:17]).set_index("ticker")
    r = np.log(close["A"]).diff().iloc[9:14]
    assert out.loc["A", "end_date"] == days[13].strftime("%Y-%m-%d")
    assert np.isclose(out.loc["A", "realized_var"], (r ** 2).sum())
    assert np.isclose(out.loc["A", "realized_ret"], r.sum())
    assert out.loc["A", "inside90"] == int(abs(r.sum()) <= 1.6 * 0.02)
    assert out.loc["C", "status"] == "no_data"                      # counted, not dropped
    assert np.isclose(out.loc["A", "qlike"], evaluate.qlike((r ** 2).sum(), 0.02 ** 2))


# ------------------------------------------------------------------ live = backtest


@pytest.fixture(scope="module")
def synth():
    long, dates = fake_long()
    return long, dates, panel_from(long)


def test_live_forecast_equals_walk_forward_backtest(synth):
    """A forecast made today with data up to today must equal the backtest's
    forecast for the same day made from the FULL history (which includes later data)."""
    long, dates, full = synth
    T = 1200
    cut = panel_from(long, end=dates[T])
    rows = live.forecast_latest(cut, H, processes=1, ml_kwargs=ML).set_index(["ticker", "horizon", "model"])
    g = models.garch(full, H, processes=1)
    oos = int(np.searchsorted(full.dates, pd.Timestamp("2008-01-01"))) - 1
    for h in H:
        bt = {"naive": models.hist_vol(full, h, 21), "garch": g[h],
              "har": models.walk_forward_ml(full, h, "har", oos, **ML),
              "lgbm": models.walk_forward_ml(full, h, "lgbm", oos, **ML)}
        bt["blend"] = np.exp(sum(np.log(bt[k]) for k in ("garch", "har", "lgbm")) / 3)
        allm = {**bt, "hist63": models.hist_vol(full, h, 63), "hist252": models.hist_vol(full, h, 252),
                "ewma": models.ewma(full, h)}          # the backtest calibrated on all of its models
        ok = evaluate.common_sample(full, allm, h, "2008-01-01")
        for m, f in bt.items():
            want = np.sqrt(f.iloc[T])
            got = rows.xs((h, m), level=("horizon", "model"))["sigma"]
            assert len(got) >= 10 and np.isfinite(want.reindex(got.index)).all()
            assert np.allclose(got.values, want.reindex(got.index).values, rtol=1e-6), f"{m} h={h} differs"
            z = np.abs(full.fwd_ret[h].values / np.sqrt(f.values))
            mult = evaluate.calibrated_multiplier(np.where(ok, z, np.nan), ok, h, 0.90)[T]
            got_m = rows.xs((h, m), level=("horizon", "model"))["mult90"].iloc[0]
            assert np.isclose(got_m, mult), f"{m} h={h} range multiplier differs"


# ------------------------------------------------------------------ end to end


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "prices.sqlite")
    monkeypatch.setattr(config, "LEDGER_PATH", tmp_path / "ledger.sqlite")
    monkeypatch.setattr(config, "SITE_DIR", tmp_path / "site")
    monkeypatch.setattr(config, "SITE_URL", "https://tremor.test")
    # The daily job also rebuilds the web app's correlation model. Keep it in the test
    # folder so running the tests never overwrites a real data/riskmodel.npz.
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(tmp_path / "riskmodel.npz"))
    return tmp_path


def load_prices(long, upto):
    with db.connect() as con:
        tick = sorted(long["ticker"].unique())
        con.executemany("INSERT OR REPLACE INTO tickers VALUES (?,?,?,?)",
                        [(t, "etf" if t == "SPY" else "stock", f"{t} Corp", None) for t in tick])
        con.executemany("INSERT OR REPLACE INTO membership VALUES (?,?,NULL)",
                        [(t, "2000-01-01") for t in tick if t != "SPY"])
        db.upsert_prices(con, long[long["date"] <= upto])


def test_daily_job_end_to_end(env, synth, monkeypatch):
    from tremor import daily, site
    long, dates, _ = synth
    src = sources.FrameSource(long, name="frame")
    monkeypatch.setattr(sources, "get_source", lambda name=None: src)

    d0 = dates[1200]
    load_prices(long, d0.strftime("%Y-%m-%d"))
    s = daily.run(skip_ingest=True, processes=1, ml_kwargs=ML, now=utc(d0.year, d0.month, d0.day, 23))
    assert s["run"]["on_time"] and s["chain"][0]
    assert (env / "riskmodel.npz").exists()            # written inside the test folder, not data/
    # running again the same evening logs nothing new
    again = daily.run(skip_ingest=True, processes=1, ml_kwargs=ML, now=utc(d0.year, d0.month, d0.day, 23, 30))
    assert "already logged" in again["run"]

    # six trading days later the 5-day forecasts are due, the 21-day ones are not
    d1 = dates[1206]
    load_prices(long, d1.strftime("%Y-%m-%d"))
    s = daily.run(skip_ingest=True, processes=1, ml_kwargs=ML, now=utc(d1.year, d1.month, d1.day, 23))
    with ledger.connect() as con:
        out = pd.read_sql("SELECT * FROM outcomes", con)
    assert len(out) and set(out["horizon"]) == {5}
    assert (out["as_of"] == d0.strftime("%Y-%m-%d")).all()
    assert s["chain"][0]

    root = config.SITE_DIR
    pages = {p: (root / p.strip("/") / "index.html").read_text() for p in
             ("/scorecard/", "/scorecard/methodology/", "/scorecard/backtest/", "/scorecard/log/",
              f"/scorecard/log/{d0:%Y-%m-%d}/")}
    titles = set()
    for path, html in pages.items():
        title = re.search(r"<title>(.+?)</title>", html).group(1)
        titles.add(title)
        assert re.search(r'<meta name="description" content=".{50,}">', html), path
        assert f'<link rel="canonical" href="https://tremor.test{path}">' in html
        assert "not investment advice" in html
        low = html.lower()
        for banned in ("you should", "guaranteed return", "buy now", "sell now"):
            assert banned not in low, f"{banned!r} on {path}"
    assert len(titles) == len(pages), "every page needs its own title"
    assert 'noindex' in pages[f"/scorecard/log/{d0:%Y-%m-%d}/"]          # thin daily pages stay out of search
    assert 'noindex' not in pages["/scorecard/"]
    sm = (root / "sitemap.xml").read_text()
    assert "https://tremor.test/scorecard/methodology/" in sm and "/log/20" not in sm
    csv = pd.read_csv(root / "scorecard" / "data" / "forecasts.csv")
    assert len(csv) == len(ledger.read_forecasts(sqlite3.connect(config.LEDGER_PATH), on_time_only=False))
    # realised outcomes are close to raw price data: they stay in the private ledger, not the public CSV
    assert not {"realized_ret", "realized_var", "qlike"} & set(csv.columns)
    assert {"sigma", "mult90", "created_at", "inside90", "status"} <= set(csv.columns)
    assert "Too early to judge" in pages["/scorecard/"]
    assert site.build(root) == root                                     # rebuild is repeatable


def test_daily_log_shows_hit_or_miss_but_not_the_realised_move():
    df = pd.DataFrame([dict(as_of="2026-12-14", ticker="AAA", horizon=5, model=live.HEADLINE, sigma=0.03,
                            mult90=1.6, status="scored", realized_ret=0.0123, inside90=1)])
    from tremor import site
    (row,) = site.day_rows(df, "2026-12-14", {"AAA": "Alpha"})
    assert row[5]["inside"] is True and "actual" not in row[5]
