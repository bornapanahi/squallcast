"""Offline tests for tools/tiingo_coverage.py (no network, no key)."""
import importlib.util
import json
from pathlib import Path

import pandas as pd

spec = importlib.util.spec_from_file_location(
    "tiingo_coverage", Path(__file__).resolve().parent.parent / "tools" / "tiingo_coverage.py")
tc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tc)


def _inputs():
    cal = pd.Index(pd.bdate_range("2008-01-01", "2009-12-31").strftime("%Y-%m-%d"))
    stints = pd.DataFrame([
        {"ticker": "OLD", "start_date": "2000-01-01", "end_date": "2008-06-30",
         "first_day": "2008-01-01", "last_day": "2008-06-30"},
        {"ticker": "GONE", "start_date": "2008-03-03", "end_date": "2009-12-31",
         "first_day": "2008-03-03", "last_day": "2009-12-31"},
    ])
    stints["trading_days"] = [((cal >= f) & (cal <= l)).sum()
                              for f, l in zip(stints.first_day, stints.last_day)]
    years = pd.DataFrame({"year": [2008, 2009], "member_stock_days": [1000, 1000],
                          "yahoo_stock_days": [800, 900], "yahoo_coverage": [0.8, 0.9]})
    return stints, cal, years


def test_spread_order_interleaves_years():
    s = pd.DataFrame({"ticker": ["A", "B", "C", "D"],
                      "first_day": ["2005-01-03", "2005-01-03", "2010-01-04", "2020-01-02"]})
    assert tc.spread_order(s) == ["A", "C", "D", "B"]


def test_catalogue_match_flags_reused_symbol():
    stints, _, _ = _inputs()
    cat = pd.DataFrame({"ticker": ["OLD", "GONE"], "exchange": ["NYSE", "NYSE"],
                        "assetType": ["Stock", "Stock"], "priceCurrency": ["USD", "USD"],
                        "startDate": ["1990-01-02", "2015-01-02"], "endDate": ["2008-06-30", ""]})
    m = tc.catalogue_match(stints, cat)
    assert list(m["catalogue"]) == ["listed, covers stint", "listed, other dates"]


def test_price_results_and_yearly(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "CACHE", tmp_path)
    stints, cal, years = _inputs()
    old_days = [d for d in cal if "2008-01-01" <= d <= "2008-06-30"]
    (tmp_path / "OLD.json").write_text(json.dumps({"status": "ok", "dates": old_days}))
    (tmp_path / "GONE.json").write_text(json.dumps({"status": "not found", "dates": []}))
    r = tc.price_results(stints, cal)
    assert list(r["tiingo_coverage"]) == [1.0, 0.0]
    cached = {"OLD": set(old_days), "GONE": set()}
    y = tc.by_year(r, cal, years, cached).set_index("year")
    assert 0 < y.at[2008, "tiingo_fill"] < 1 and y.at[2009, "tiingo_fill"] == 0
    assert y.at[2009, "est_with_tiingo"] == 0.9
    text = tc.report(r, y.reset_index())
    assert "GONE" in text and "Step 2" in text


def test_check_prices_resumes_and_stops_on_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "CACHE", tmp_path)
    monkeypatch.setattr(tc, "PAUSE_SECONDS", 0)
    stints, _, _ = _inputs()
    (tmp_path / "OLD.json").write_text(json.dumps({"status": "ok", "dates": []}))
    calls = []

    def fake(t, s, e, k):
        calls.append(t)
        raise tc.RateLimited("hourly limit")
    monkeypatch.setattr(tc, "fetch_prices", fake)
    tc.check_prices(stints, "k", None)
    assert calls == ["GONE"] and not (tmp_path / "GONE.json").exists()
