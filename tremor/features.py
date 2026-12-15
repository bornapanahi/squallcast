"""Turn raw prices into (a) model inputs and (b) the thing we forecast.

GOLDEN RULE (no leakage): everything in `Panel.feat` on row t uses prices up to
and including the close of day t. Everything in `Panel.target` on row t uses
ONLY days t+1 ... t+h. The two never overlap.
"""
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import config, db, universe

STALE_WINDOW = 63
FLOOR = 1e-10   # smallest daily variance we allow before taking logs (0.001% daily vol)


@dataclass
class Panel:
    ret: pd.DataFrame                    # daily log returns, date x ticker
    mask: pd.DataFrame                   # True where ticker is in the universe that day
    is_etf: pd.Series
    feat: dict = field(default_factory=dict)      # name -> date x ticker frame
    target: dict = field(default_factory=dict)    # h -> realized variance over next h days
    fwd_ret: dict = field(default_factory=dict)   # h -> return over next h days

    @property
    def dates(self):
        return self.ret.index

    @property
    def tickers(self):
        return self.ret.columns


def forward_sum(x: pd.DataFrame, h: int) -> pd.DataFrame:
    """Row t = x[t+1] + ... + x[t+h]. NaN unless all h future days exist."""
    return x.rolling(h, min_periods=h).sum().shift(-h)


def daily_range_var(o, h, l, c) -> pd.DataFrame:
    """Garman-Klass variance plus the overnight gap. Uses the day's high/low,
    which measures a day's volatility far less noisily than close-to-close."""
    ok = (h >= l) & (l > 0) & (o > 0)
    gk = 0.5 * np.log(h / l) ** 2 - (2 * np.log(2) - 1) * np.log(c / o) ** 2
    overnight = np.log(o / c.shift(1)) ** 2
    return (gk.clip(lower=0) + overnight).where(ok)


def build_panel(close, open_, high, low, volume, mask, is_etf, vix=None,
                market="SPY", horizons=None) -> Panel:
    horizons = horizons or config.HORIZONS
    ret = np.log(close / close.shift(1))
    sq = ret ** 2
    # Data-quality gate (uses past data only). Free data contains "zombie" tickers:
    # a delisted company's symbol later reused by a thinly traded shell whose price
    # does not move for days. We drop a ticker-day when, over the last 63 days,
    # more than 20% of days had exactly zero return or more than 20% were missing.
    zero_frac = (ret == 0).astype(float).rolling(STALE_WINDOW, min_periods=STALE_WINDOW).mean()
    have_frac = ret.notna().astype(float).rolling(STALE_WINDOW, min_periods=STALE_WINDOW).mean()
    clean = (zero_frac <= 0.2) & (have_frac >= 0.8)
    mask = mask.reindex_like(ret).fillna(False).astype(bool) & clean
    p = Panel(ret=ret, mask=mask, is_etf=is_etf)

    for h in horizons:
        p.target[h] = forward_sum(sq, h)
        p.fwd_ret[h] = forward_sum(ret, h)

    def lg(x):
        return np.log(x.clip(lower=FLOOR))

    f = p.feat
    for w in (5, 21, 63, 252):          # average squared return over the last w days
        f[f"rv{w}"] = lg(sq.rolling(w, min_periods=w).mean())
    rng = daily_range_var(open_, high, low, close).fillna(sq)
    for w in (1, 5, 21):
        f[f"gk{w}"] = lg(rng.rolling(w, min_periods=w).mean())
    f["down21"] = lg((sq.where(ret < 0, 0.0)).rolling(21, min_periods=21).mean())
    f["ret5"] = ret.rolling(5, min_periods=5).sum()      # falling prices tend to raise vol
    f["ret21"] = ret.rolling(21, min_periods=21).sum()
    lv = np.log(volume.where(volume > 0))
    f["vol_surge"] = lv.rolling(5, min_periods=3).mean() - lv.rolling(63, min_periods=42).mean()

    def broadcast(s):
        return pd.DataFrame(np.repeat(s.values[:, None], ret.shape[1], axis=1),
                            index=ret.index, columns=ret.columns)

    if market in ret.columns:           # market-wide volatility, same value for every ticker
        f["mkt_rv5"] = broadcast(f["rv5"][market])
        f["mkt_rv21"] = broadcast(f["rv21"][market])
    if vix is not None:
        v = np.log(vix.reindex(ret.index).ffill(limit=3))
        f["vix"] = broadcast(v)
    f["is_etf"] = broadcast(pd.Series(0.0, index=ret.index)) + is_etf.reindex(ret.columns).astype(float).values
    return p


def load_panel(horizons=None, end=None) -> Panel:
    """end: last date to include (live use: the last fully closed session).
    Rows after it are dropped BEFORE anything is computed."""
    with db.connect() as con:
        fields = {k: db.load_field(con, k) for k in ("close", "open", "high", "low", "volume")}
        kinds = pd.Series(dict(con.execute("SELECT ticker, kind FROM tickers").fetchall()))
        aux = [t for t in fields["close"].columns if kinds.get(t) == "aux"]
        vix = fields["close"]["^VIX"] if "^VIX" in fields["close"].columns else None
        for k in fields:
            fields[k] = fields[k].drop(columns=aux)
        # only keep days the US market was open (SPY traded)
        days = fields["close"]["SPY"].dropna().index
        if end is not None:
            days = days[days <= pd.Timestamp(end)]
        for k in fields:
            fields[k] = fields[k].reindex(days)
        mask = universe.membership_mask(con, days, fields["close"].columns)
    is_etf = (kinds.reindex(fields["close"].columns) == "etf")
    return build_panel(fields["close"], fields["open"], fields["high"], fields["low"],
                       fields["volume"], mask, is_etf, vix=vix, horizons=horizons)
