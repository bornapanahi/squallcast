"""Volatility forecasters.

Every function returns a date x ticker frame: the forecast, made at the close of
day t, of the TOTAL variance over the next h trading days (t+1 ... t+h).
Take the square root and you get the expected size of the h-day move.

Baselines (simple, hard to beat):
  hist_vol   "the next week will be like the last N days"
  ewma       same, but recent days count more (RiskMetrics, lambda = 0.94)
  garch      GARCH(1,1): vol clusters, then drifts back to a long-run level
Models (must EARN their place by beating the baselines out of sample):
  har        linear regression on past vol at several lookbacks + market vol + VIX
  lgbm       gradient-boosted trees on the same kind of inputs
"""
import warnings
from multiprocessing import Pool

import numpy as np
import pandas as pd

from .features import Panel

# ----------------------------------------------------------------- baselines


def hist_vol(panel: Panel, h: int, window: int) -> pd.DataFrame:
    sq = panel.ret ** 2
    return sq.rolling(window, min_periods=int(window * 0.8)).mean() * h


def ewma(panel: Panel, h: int, lam: float = 0.94, warmup: int = 63) -> pd.DataFrame:
    sq = panel.ret ** 2
    v = sq.ewm(alpha=1 - lam, adjust=True, min_periods=warmup, ignore_na=True).mean()
    return v.where(sq.notna()) * h


# --------------------------------------------------------------------- GARCH

GARCH_REFIT = 63        # re-estimate parameters every quarter
GARCH_WINDOW = 2520     # on at most the last 10 years
GARCH_MIN = 504


def _garch_sum(next_var, omega, pers, h):
    """Sum of expected daily variances over the next h days."""
    total = np.zeros_like(next_var)
    f = next_var.copy()
    for _ in range(h):
        total += f
        f = omega + pers * f
    return total


def _garch_one(args):
    """Walk one ticker forward. Parameters used on day t were estimated only
    from returns up to the most recent refit date <= t."""
    r, refit_pos, horizons = args          # r: full-length array (pct returns, NaN = no data)
    from arch import arch_model
    n = len(r)
    out = {h: np.full(n, np.nan) for h in horizons}
    valid = np.flatnonzero(~np.isnan(r))
    if len(valid) < GARCH_MIN:
        return out
    params = None
    for j, pos in enumerate(refit_pos):
        end = refit_pos[j + 1] if j + 1 < len(refit_pos) else n
        hist = valid[valid <= pos]
        if len(hist) < GARCH_MIN:
            continue
        y = r[hist[-GARCH_WINDOW:]]
        fitted_var = None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                res = arch_model(y, mean="Constant", vol="GARCH", p=1, q=1,
                                 rescale=False).fit(disp="off", show_warning=False)
            mu, om, al, be = (float(x) for x in res.params.values)
            if res.convergence_flag == 0 and om > 0 and al >= 0 and be >= 0 and np.isfinite([mu, om, al, be]).all():
                params = (mu, om, al, min(al + be, 0.9995))
                fitted_var = float(res.conditional_volatility[-1]) ** 2
        except Exception:
            pass
        if params is None:
            continue
        mu, om, al, pers = params
        be = pers - al
        if fitted_var is None:              # fit failed this time: keep old params
            fitted_var = float(np.var(y[-63:]))
        # fitted_var is the variance FOR day hist[-1]; roll it forward day by day
        seg = valid[(valid >= hist[-1]) & (valid < end)]
        var_t = fitted_var
        nxt = np.empty(len(seg))
        for k, t in enumerate(seg):
            var_next = om + al * (r[t] - mu) ** 2 + be * var_t     # uses return of day t only
            nxt[k] = var_next
            var_t = var_next
        keep = seg >= pos
        for h in horizons:
            out[h][seg[keep]] = _garch_sum(nxt[keep], om, pers, h) / 1e4
    return out


def garch(panel: Panel, horizons, processes: int = 4, first_pos: int = GARCH_MIN) -> dict:
    n = len(panel.dates)
    refit_pos = list(range(first_pos - first_pos % GARCH_REFIT, n, GARCH_REFIT))
    R = panel.ret.values * 100.0
    jobs = [(R[:, i].copy(), refit_pos, list(horizons)) for i in range(R.shape[1])]
    if processes > 1:
        with Pool(processes) as pool:
            res = pool.map(_garch_one, jobs, chunksize=4)
    else:
        res = [_garch_one(j) for j in jobs]
    return {h: pd.DataFrame(np.column_stack([r[h] for r in res]),
                            index=panel.dates, columns=panel.tickers) for h in horizons}


# ------------------------------------------------- learned models (HAR, LGBM)

HAR_FEATS = ["rv5", "rv21", "rv63", "rv252", "gk5", "mkt_rv5", "mkt_rv21", "vix"]
ML_REFIT = 252          # retrain once a year
LGBM_PARAMS = dict(      # fixed up front. NOT tuned on test data (that would be overfitting)
    objective="regression", learning_rate=0.05, num_leaves=31, min_data_in_leaf=500,
    feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=1.0,
    verbose=-1, seed=7, deterministic=True, force_row_wise=True, num_threads=4,
)
LGBM_ROUNDS = 300


def _stack(panel: Panel, names) -> np.ndarray:
    """(n_dates, n_tickers, n_features) cube."""
    return np.stack([panel.feat[k].values for k in names], axis=2)


def walk_forward_ml(panel: Panel, h: int, kind: str, start_pos: int,
                    feats=None, train_step: int = 5, refit: int = ML_REFIT,
                    min_train: int = 5000, lgbm_params: dict | None = None) -> pd.DataFrame:
    """Train on the past, predict the next block, roll forward, repeat.

    Leakage guard ("purge"): the label of row t needs days t+1..t+h. At refit
    position R we therefore train only on rows t <= R - h, whose labels were
    fully known by day R. Rows predicted are strictly after R.
    """
    feats = feats or (HAR_FEATS if kind == "har" else sorted(panel.feat))
    feats = [f for f in feats if f in panel.feat]
    X = _stack(panel, feats)
    y = np.log(np.clip(panel.target[h].values, 1e-10 * h, None))
    y[np.isnan(panel.target[h].values)] = np.nan
    usable = panel.mask.values & np.isfinite(X).all(axis=2)
    n = len(panel.dates)
    pred = np.full(y.shape, np.nan)

    for R in range(start_pos, n, refit):
        tr_rows = np.arange(0, R - h + 1)
        tr_rows = tr_rows[tr_rows % train_step == 0]      # skip heavily overlapping labels
        m = usable[tr_rows] & np.isfinite(y[tr_rows])
        Xtr, ytr = X[tr_rows][m], y[tr_rows][m]
        if len(ytr) < min_train:
            continue
        te = slice(R + 1, min(R + refit, n - 1) + 1)
        mte = usable[te]
        Xte = X[te][mte]
        if kind == "har":
            A = np.column_stack([np.ones(len(Xtr)), Xtr])
            coef, *_ = np.linalg.lstsq(A, ytr, rcond=None)
            fit_tr = A @ coef
            p = np.column_stack([np.ones(len(Xte)), Xte]) @ coef
        elif kind == "lgbm":
            import lightgbm as lgb
            booster = lgb.train({**LGBM_PARAMS, **(lgbm_params or {})}, lgb.Dataset(Xtr, ytr, feature_name=feats),
                                num_boost_round=LGBM_ROUNDS)
            fit_tr = booster.predict(Xtr)
            p = booster.predict(Xte)
        else:
            raise ValueError(kind)
        # we predicted log-variance; exp() of an average log is biased low, so
        # correct with a factor measured on TRAINING data only
        # (residuals capped at +/-4 so a handful of bad data points cannot blow it up)
        smear = float(np.mean(np.exp(np.clip(ytr - fit_tr, -4, 4))))
        block = pred[te]
        block[mte] = np.exp(p) * smear
        pred[te] = block
    return pd.DataFrame(pred, index=panel.dates, columns=panel.tickers)
