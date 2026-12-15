"""The most important test in the project.

Idea: a forecast made on day T must not change if we alter what happens AFTER
day T. So we build forecasts twice, once with the full price history and once
with the future chopped off, and demand identical numbers up to day T.
If any model peeks at the future, this test fails.
"""
import numpy as np
import pandas as pd
import pytest

from tremor import evaluate, features, models

H = [5, 21]
N_DAYS, N_TICK = 1400, 12
# The models retrain at day 1104. Cutting the data at day 1105 means any training
# label that needed days after 1105 is simply missing in the cut run. If training
# is not "purged" properly, the two runs disagree and the test fails.
CUT = 1106


def fake_prices(seed=0):
    """Random prices with volatility clustering, so GARCH has something to fit."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2010-01-01", periods=N_DAYS)
    cols = [f"T{i}" for i in range(N_TICK - 1)] + ["SPY"]
    var = np.full(N_TICK, 1e-4)
    rets = np.zeros((N_DAYS, N_TICK))
    for t in range(N_DAYS):
        rets[t] = rng.standard_normal(N_TICK) * np.sqrt(var)
        var = 2e-6 + 0.08 * rets[t] ** 2 + 0.90 * var
    close = pd.DataFrame(100 * np.exp(rets.cumsum(0)), index=dates, columns=cols)
    open_ = close.shift(1).fillna(100) * np.exp(rng.normal(0, 0.003, close.shape))
    high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, 0.004, close.shape)))
    low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, 0.004, close.shape)))
    vol = pd.DataFrame(rng.lognormal(13, 0.3, close.shape), index=dates, columns=cols)
    vix = pd.Series(20 + rng.normal(0, 1, N_DAYS).cumsum() * 0.1, index=dates).clip(lower=9)
    return close, open_, high, low, vol, vix


def build(n):
    c, o, h, l, v, vix = (x.iloc[:n] for x in fake_prices())
    mask = pd.DataFrame(True, index=c.index, columns=c.columns)
    is_etf = pd.Series(False, index=c.columns)
    return features.build_panel(c, o, h, l, v, mask, is_etf, vix=vix, horizons=H)


def all_forecasts(panel):
    out = {}
    for h in H:
        out[f"hist21_{h}"] = models.hist_vol(panel, h, 21)
        out[f"ewma_{h}"] = models.ewma(panel, h)
        for kind in ("har", "lgbm"):
            out[f"{kind}_{h}"] = models.walk_forward_ml(panel, h, kind, start_pos=600, refit=126, min_train=200, train_step=1,
                                                             lgbm_params={"min_data_in_leaf": 20, "num_threads": 1})
    g = models.garch(panel, H, processes=1)
    for h in H:
        out[f"garch_{h}"] = g[h]
    return out


@pytest.fixture(scope="module")
def both():
    return build(N_DAYS), build(CUT)


def test_features_do_not_see_the_future(both):
    full, cut = both
    for name, f in full.feat.items():
        a, b = f.iloc[:CUT].values, cut.feat[name].values
        assert np.allclose(a, b, equal_nan=True), f"feature {name} changes when the future changes"
    assert (full.mask.iloc[:CUT].values == cut.mask.values).all(), "universe mask changes with the future"


def test_targets_only_use_the_future(both):
    full, _ = both
    r = full.ret
    for h in H:
        t = 700
        expect = (r.iloc[t + 1:t + 1 + h] ** 2).sum()
        assert np.allclose(full.target[h].iloc[t].values, expect.values)


def test_forecasts_do_not_see_the_future(both):
    full, cut = both
    fa, fb = all_forecasts(full), all_forecasts(cut)
    for name in fa:
        a, b = fa[name].iloc[:CUT].values, fb[name].values
        assert np.isfinite(b[-1]).any(), f"{name} produced no forecast on the last day"
        assert np.allclose(a, b, rtol=1e-6, equal_nan=True), f"{name} LEAKS: forecast depends on future data"


def test_no_forecast_before_first_training():
    p = build(N_DAYS)
    f = models.walk_forward_ml(p, 5, "har", start_pos=600, refit=126, min_train=200)
    assert f.iloc[:601].isna().all().all()
    assert f.iloc[601:].notna().any().any()


def test_calibration_multiplier_uses_only_known_outcomes():
    rng = np.random.default_rng(1)
    z = np.abs(rng.standard_normal((900, 40)))
    ok = np.ones_like(z, bool)
    m1 = evaluate.calibrated_multiplier(z, ok, h=5, level=0.9)
    z2 = z.copy(); z2[700:] *= 50                    # wreck the future
    m2 = evaluate.calibrated_multiplier(z2, ok, h=5, level=0.9)
    assert np.allclose(m1[:705], m2[:705], equal_nan=True)
    assert abs(np.nanmean(m1) - 1.645) < 0.1         # for normal data, ~1.645 sigmas = 90%


def test_garch_recovers_volatility_level():
    p = build(N_DAYS)
    g = models.garch(p, [5], processes=1)[5]
    ok = g.notna() & p.target[5].notna()
    ratio = (p.target[5][ok].stack().mean() / g[ok].stack().mean())
    assert 0.8 < ratio < 1.25                        # forecasts are the right size on average
