"""Turn the ledger into scorecard numbers and plain-English sentences.

Only on-time forecasts count (logged before the next market open). Each method
version is scored separately, so a changed method starts its track record from zero.
Every model is compared on exactly the same forecasts.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import config, evaluate, live

# Before drawing conclusions we want at least 20 non-overlapping forecast windows
# and at least 60 trading days: 100 days for 1-week forecasts, 420 for 1-month ones.
# With fewer, overlapping windows make the statistics unreliable.
MIN_WINDOWS, MIN_DAYS = 20, 60


def min_days_for_verdict(h: int) -> int:
    return max(MIN_DAYS, MIN_WINDOWS * h)


def months(days: int) -> str:
    m = round(days / 21)
    return f"about {m} months" if m < 18 else f"about {days / 252:.1f} years"
MODEL_LABELS = {
    "blend": "Tremor blend (headline)",
    "garch": "GARCH(1,1) (standard benchmark)",
    "naive": "Naive: last 21 days repeat",
    "har": "HAR regression (learned)",
    "lgbm": "LightGBM (learned)",
    "hist21": "Naive: last 21 days repeat",
    "hist63": "Naive: last 63 days repeat",
    "hist252": "Naive: last 252 days repeat",
    "ewma": "EWMA (RiskMetrics)",
}
HORIZON_LABELS = {5: "1 week (5 trading days)", 21: "1 month (21 trading days)"}
HORIZON_SHORT = {5: "1-week", 21: "1-month"}


def nw_se(x: np.ndarray, lags: int) -> float:
    """Standard error of the mean with Newey-West correction (results on nearby
    days overlap, so plain standard errors would look too confident)."""
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 2:
        return math.nan
    e = x - x.mean()
    var = (e @ e) / n
    for k in range(1, min(lags, n - 1) + 1):
        var += 2 * (1 - k / (lags + 1)) * (e[k:] @ e[:-k]) / n
    return float(math.sqrt(max(var, 0) / n))


@dataclass
class ModelScore:
    model: str
    label: str
    n: int
    coverage: float                 # % of real moves inside the 90% range
    coverage_lo: float              # rough 95% uncertainty band for the coverage
    coverage_hi: float
    qlike: float
    vs_garch_pct: float             # % QLIKE difference vs GARCH (negative = better)
    t_vs_garch: float


@dataclass
class HorizonScore:
    horizon: int
    label: str
    n_days: int                     # trading days with scored forecasts
    n_forecasts: int                # scored forecasts per model
    n_no_data: int
    n_pending: int
    first: str | None
    last: str | None
    models: list = field(default_factory=list)
    monthly: list = field(default_factory=list)      # headline coverage by month
    verdict: list = field(default_factory=list)      # plain-English sentences
    enough: bool = False


def score_horizon(df: pd.DataFrame, h: int) -> HorizonScore:
    d = df[df["horizon"] == h]
    pending = int(d[d["status"].isna() & (d["model"] == live.HEADLINE)].shape[0])
    no_data = int(d[(d["status"] == "no_data") & (d["model"] == live.HEADLINE)].shape[0])
    s = d[d["status"] == "scored"].copy()
    # same forecasts for every model: keep (as_of, ticker) pairs scored for all of them
    present = s.groupby(["as_of", "ticker"])["model"].nunique()
    full = present[present == s["model"].nunique()].index if len(s) else present.index
    s = s.set_index(["as_of", "ticker"]).loc[full].reset_index() if len(s) else s
    head = s[s["model"] == live.HEADLINE]
    hs = HorizonScore(horizon=h, label=HORIZON_LABELS.get(h, f"{h} trading days"),
                      n_days=int(head["as_of"].nunique()), n_forecasts=len(head),
                      n_no_data=no_data, n_pending=pending,
                      first=head["as_of"].min() if len(head) else None,
                      last=head["as_of"].max() if len(head) else None)
    if head.empty:
        hs.verdict = [f"No {HORIZON_SHORT.get(h, '')} forecasts have been scored yet. "
                      f"Each one is scored {h} trading days after it is made."]
        return hs
    daily_q = {m: g.groupby("as_of")["qlike"].mean() for m, g in s.groupby("model")}
    ref_q = s[s["model"] == "garch"]["qlike"].mean()
    for m in live.MODELS:
        g = s[s["model"] == m]
        if g.empty:
            continue
        cov_daily = g.groupby("as_of")["inside90"].mean().values * 100
        cov = float(g["inside90"].mean() * 100)
        se = nw_se(cov_daily, lags=2 * h)
        q = float(g["qlike"].mean())
        t = (evaluate.nw_tstat((daily_q[m] - daily_q["garch"]).values, lags=2 * h)
             if m != "garch" and "garch" in daily_q else math.nan)
        hs.models.append(ModelScore(
            model=m, label=MODEL_LABELS.get(m, m), n=len(g), coverage=cov,
            coverage_lo=max(0.0, cov - 2 * se) if np.isfinite(se) else math.nan,
            coverage_hi=min(100.0, cov + 2 * se) if np.isfinite(se) else math.nan,
            qlike=q, vs_garch_pct=(q / ref_q - 1) * 100 if m != "garch" else 0.0, t_vs_garch=t))
    m = head.assign(month=head["as_of"].str[:7]).groupby("month")
    hs.monthly = [dict(month=k, coverage=float(v["inside90"].mean() * 100), n=len(v),
                       days=int(v["as_of"].nunique())) for k, v in m]
    hs.enough = hs.n_days >= min_days_for_verdict(h)
    hs.verdict = verdict(hs)
    return hs


def _cmp_sentence(name: str, ms: ModelScore, enough: bool) -> str:
    pct = abs(ms.vs_garch_pct)
    word = "lower" if ms.vs_garch_pct < 0 else "higher"
    base = f"{name} had {pct:.1f}% {word} forecast error than the GARCH benchmark"
    if not enough or not np.isfinite(ms.t_vs_garch):
        return base + ". It is too early to tell whether that gap is real or luck."
    if abs(ms.t_vs_garch) >= 2:
        return base + (", and the gap is large enough that luck is an unlikely explanation."
                       if ms.vs_garch_pct < 0 else
                       ", and the gap is large enough that this looks like a real weakness.")
    return base + ", but the gap is small enough to be luck. We count that as no clear difference."


def verdict(hs: HorizonScore) -> list[str]:
    by = {m.model: m for m in hs.models}
    head = by.get(live.HEADLINE)
    out = []
    if not hs.enough:
        need = min_days_for_verdict(hs.horizon)
        out.append(f"Too early to judge. Only {hs.n_days} trading days of {HORIZON_SHORT[hs.horizon]} forecasts "
                   f"have been scored so far; we wait for at least {need} ({months(need)}) "
                   "before drawing conclusions. Early numbers swing a lot because stocks tend to move together.")
    if head:
        out.append(f"Real {HORIZON_SHORT[hs.horizon]} moves landed inside our 90% range "
                   f"{head.coverage:.1f}% of the time (the target is 90%).")
        if hs.enough and np.isfinite(head.coverage_lo):
            if head.coverage_hi < 90:
                out.append("That is meaningfully below target: our ranges have been too narrow, "
                           "so real swings broke out of them more often than promised.")
            elif head.coverage_lo > 90:
                out.append("That is meaningfully above target: our ranges have been wider than needed.")
            else:
                out.append("That is within the normal wobble around 90%.")
        out.append(_cmp_sentence("Our headline forecast", head, hs.enough))
    for m in ("har", "lgbm"):
        if m in by:
            out.append(_cmp_sentence(f"On its own, the {by[m].label.split(' (')[0]} model", by[m], hs.enough))
    if "naive" in by and head:
        out.append(f"For reference, the naive baseline (assume the last 21 days repeat) had "
                   f"{abs(by['naive'].vs_garch_pct):.1f}% {'higher' if by['naive'].vs_garch_pct > 0 else 'lower'} "
                   "error than GARCH.")
    return out


# ------------------------------------------------------------------ backtest


def load_backtest(path=None) -> dict:
    path = path or config.REPORT_DIR / "backtest_results.json"
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    out = {}
    for h, r in raw.items():
        cov = {c["index"]: c for c in r["coverage"]}
        rows = []
        for s in r["scores"]:
            m = s["index"]
            rows.append(dict(model=m, label=MODEL_LABELS.get(m, m), qlike=s["qlike"],
                             vs_garch=s.get("qlike_vs_garch_pct"), t=s.get("t_vs_garch"),
                             coverage=cov.get(m, {}).get("calibrated_90"),
                             worst=cov.get(m, {}).get("cal90_worst_year")))
        etf = {s["index"]: s for s in r["scores_etf"]}
        years = [y for y in r["by_year"] if y.get("blend") == y.get("blend")]   # drop NaN years
        out[int(h)] = dict(n_obs=r["n_obs"], n_days=r["n_days"], n_tickers=r["n_tickers"], rows=rows,
                           etf_blend=etf.get("blend", {}).get("qlike_vs_garch_pct"),
                           etf_blend_t=etf.get("blend", {}).get("t_vs_garch"),
                           years=[dict(year=y["index"], blend=y.get("blend"), har=y.get("har"),
                                       lgbm=y.get("lgbm")) for y in years])
    return out


# ------------------------------------------------------------------ snapshot


def pct_range(sigma: float, mult: float) -> tuple[float, float]:
    """90% range of the h-day price change, in percent (log-symmetric)."""
    return (math.exp(-mult * sigma) - 1) * 100, (math.exp(mult * sigma) - 1) * 100


def latest_snapshot(df: pd.DataFrame, tickers=("SPY", "QQQ", "IWM", "TLT", "GLD")) -> dict:
    """Headline ranges from the most recent run, for a few well-known funds."""
    if df.empty:
        return {}
    last = df["as_of"].max()
    d = df[(df["as_of"] == last) & (df["model"] == live.HEADLINE)]
    rows = []
    for t in tickers:
        r = {"ticker": t}
        for h in (5, 21):
            x = d[(d["ticker"] == t) & (d["horizon"] == h)]
            if len(x):
                lo, hi = pct_range(float(x["sigma"].iloc[0]), float(x["mult90"].iloc[0]))
                r[h] = dict(lo=lo, hi=hi)
        if len(r) > 1:
            rows.append(r)
    return dict(as_of=last, rows=rows)
