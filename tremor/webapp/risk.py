"""Portfolio risk maths. Pure functions, no database and no web code.

The question: we have a forecast of how much each holding may swing (its sigma,
from the forecast ledger). How much may the whole portfolio swing?

A weighted average of the holdings' sigmas is the wrong answer unless every
holding moves in lockstep. Holdings that do not move together partly cancel
out, so the portfolio swings less than its average holding. The standard
formula takes that into account:

    portfolio variance = sum over all pairs (i, j) of
                         weight_i * weight_j * sigma_i * sigma_j * correlation_ij

where correlation_ij is +1 if the two always move together, 0 if unrelated.
In matrix form: variance = w' (D R D) w, with D the diagonal of sigmas and R
the correlation matrix.

Known limits (also shown to users on the method page):
- Correlations are measured from the past year. In a market panic they tend to
  jump towards 1, so diversification helps least exactly when it is needed most.
  We therefore always show the "everything moves together" figure next to the estimate.
- The per-holding forecasts are tested on the public scorecard. The portfolio
  figure adds the correlation step, checked only in a backtest on random
  portfolios (see tremor/webapp/validate.py), not yet on live data.
- Weights are treated as fixed over the forecast window, and returns are
  assumed to centre on zero. Options, short positions and leverage are not supported.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .. import config

# Fixed scale for the 0-100 risk score. It never changes with market conditions
# or between users, so the same swing always gets the same score and a rising
# score always means a larger estimated swing.
SCORE_LOW_VOL, SCORE_HIGH_VOL = 0.03, 1.00        # annualised volatility mapped to 0 and 100
LEVELS = [                                         # (upper bound of annualised vol, label)
    (0.06, "Very low"), (0.11, "Low"), (0.18, "Moderate"),
    (0.28, "Elevated"), (0.45, "High"), (math.inf, "Very high"),
]


def annualised(sigma: float, horizon: int) -> float:
    """Convert an h-day sigma to a yearly figure (the usual way volatility is quoted)."""
    return float(sigma) * math.sqrt(config.TRADING_DAYS / horizon)


def score(sigma: float, horizon: int) -> int:
    """0-100 on a fixed log scale: 3% a year or less scores 0, 100% or more scores 100.
    For reference, a broad stock index at 15% a year scores about 46."""
    vol = annualised(sigma, horizon)
    if not vol > 0:
        return 0
    x = math.log(vol / SCORE_LOW_VOL) / math.log(SCORE_HIGH_VOL / SCORE_LOW_VOL)
    return int(round(100 * min(1.0, max(0.0, x))))


def level(sigma: float, horizon: int) -> str:
    vol = annualised(sigma, horizon)
    for bound, label in LEVELS:
        if vol < bound:
            return label
    return LEVELS[-1][1]


@dataclass
class PortfolioRisk:
    sigma: float                # estimated std dev of the portfolio's h-day return
    sigma_together: float       # if every holding moved in lockstep (correlation 1): the weighted average
    sigma_unrelated: float      # if holdings were completely unrelated (correlation 0)
    contributions: np.ndarray   # share of portfolio variance from each holding (sums to 1)
    avg_correlation: float      # weight-averaged correlation between different holdings

    @property
    def diversification(self) -> float:
        """How much lower the estimate is than the lockstep figure (0 = no benefit)."""
        return 1 - self.sigma / self.sigma_together if self.sigma_together > 0 else 0.0


def portfolio_risk(weights, sigmas, corr) -> PortfolioRisk:
    """weights: share of portfolio value in each holding (>= 0, summing to 1; a cash
    holding has sigma 0). sigmas: forecast sigma of each holding for one horizon.
    corr: correlation matrix of the holdings, in the same order."""
    w = np.asarray(weights, float)
    s = np.asarray(sigmas, float)
    r = np.asarray(corr, float)
    n = len(w)
    if r.shape != (n, n) or len(s) != n:
        raise ValueError("weights, sigmas and corr must have matching sizes")
    if n == 0 or (w < 0).any() or (s < 0).any() or not np.isfinite(w).all() or not np.isfinite(s).all():
        raise ValueError("weights and sigmas must be finite and non-negative")
    if abs(w.sum() - 1) > 1e-6:
        raise ValueError("weights must sum to 1")
    ws = w * s
    cov_w = s * (r @ ws)                    # (D R D w)_i
    var = float(w @ cov_w)
    var = max(var, 0.0)
    together = float(ws.sum())
    unrelated = float(math.sqrt((ws ** 2).sum()))
    contrib = (w * cov_w) / var if var > 0 else np.zeros(n)
    off = np.outer(ws, ws)
    np.fill_diagonal(off, 0.0)
    avg_corr = float((off * r).sum() / off.sum()) if off.sum() > 0 else float("nan")
    return PortfolioRisk(sigma=math.sqrt(var), sigma_together=together, sigma_unrelated=unrelated,
                         contributions=contrib, avg_correlation=avg_corr)


def pct_range(sigma: float, mult: float) -> tuple[float, float]:
    """90% range of the h-day change, in percent (same formula as the scorecard)."""
    return (math.exp(-mult * sigma) - 1) * 100, (math.exp(mult * sigma) - 1) * 100
