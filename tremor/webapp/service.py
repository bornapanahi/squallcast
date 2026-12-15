"""What the app does, without any web code: read forecasts from the ledger, work
out a portfolio's risk, keep its history, and raise change notices.

Every user's figures come from the same forecasts and the same formula. A plan
only changes how often a portfolio is refreshed and which views are shown.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import statistics
from datetime import date, datetime, timedelta

import numpy as np
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from .. import config, live
from . import risk, riskmodel, settings, store
from .riskmodel import CASH, RiskModel

H_WEEK, H_MONTH = 5, 21
MARKET = "SPY"
KEY_FUNDS = [                    # shown on the market page, in this order
    ("SPY", "US large companies (S&P 500)"), ("QQQ", "US technology-heavy (Nasdaq 100)"),
    ("IWM", "US small companies"), ("EFA", "Developed markets outside the US"),
    ("EEM", "Emerging markets"), ("AGG", "US bonds, broad"), ("TLT", "US Treasury bonds, long-dated"),
    ("GLD", "Gold"),
]
SECTOR_FUNDS = [
    ("XLK", "Technology"), ("XLF", "Financials"), ("XLE", "Energy"), ("XLV", "Health care"),
    ("XLY", "Consumer discretionary"), ("XLP", "Consumer staples"), ("XLI", "Industrials"),
    ("XLU", "Utilities"), ("XLB", "Materials"), ("XLRE", "Real estate"), ("XLC", "Communication services"),
]


class UserError(Exception):
    """A problem the user can fix. The message is shown to them as written."""


# ------------------------------------------------------------------ reading the forecast ledger

_fc_cache: dict = {}


def _ledger():
    """Read-only connection to the forecast ledger, or None if there is no ledger yet."""
    path = config.LEDGER_PATH
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True), path.stat().st_mtime_ns
    except (sqlite3.Error, OSError):
        return None, None


def run_dates() -> list[str]:
    con, _ = _ledger()
    if con is None:
        return []
    try:
        return [d for (d,) in con.execute("SELECT as_of FROM runs ORDER BY as_of")]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def forecasts_for(as_of: str) -> dict[str, dict[int, tuple[float, float]]]:
    """{ticker: {horizon: (sigma, mult90)}} for the headline forecast logged on one date."""
    con, mtime = _ledger()
    if con is None:
        return {}
    key = (str(config.LEDGER_PATH), as_of)
    try:
        hit = _fc_cache.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
        out: dict = {}
        for t, h, s, m in con.execute("SELECT ticker, horizon, sigma, mult90 FROM forecasts "
                                      "WHERE as_of = ? AND model = ?", (as_of, live.HEADLINE)):
            out.setdefault(t, {})[int(h)] = (float(s), float(m))
        out = {t: v for t, v in out.items() if H_WEEK in v and H_MONTH in v}
        if len(_fc_cache) > 64:
            _fc_cache.clear()
        _fc_cache[key] = (mtime, out)
        return out
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def ticker_history(tickers: list[str]) -> dict[str, list[tuple[str, float, float]]]:
    """{ticker: [(as_of, sigma_week, sigma_month), ...]} across every logged run."""
    con, _ = _ledger()
    if con is None or not tickers:
        return {}
    try:
        marks = ",".join("?" * len(tickers))
        rows = con.execute(f"SELECT ticker, as_of, horizon, sigma FROM forecasts WHERE model = ? "
                           f"AND ticker IN ({marks}) ORDER BY as_of", (live.HEADLINE, *tickers)).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    tmp: dict = {}
    for t, d, h, s in rows:
        tmp.setdefault(t, {}).setdefault(d, {})[int(h)] = float(s)
    return {t: [(d, v[H_WEEK], v[H_MONTH]) for d, v in days.items() if H_WEEK in v and H_MONTH in v]
            for t, days in tmp.items()}


def weekly_anchor(dates: list[str]) -> str | None:
    """The run that free-plan portfolios use: the last run of the most recent
    COMPLETED week (a Friday run, or the last run of a week once a later week has
    a run). Before the first week completes, the latest run is used."""
    if not dates:
        return None
    last_week = date.fromisoformat(dates[-1]).isocalendar()[:2]
    for d in reversed(dates):
        dd = date.fromisoformat(d)
        if dd.isocalendar()[:2] != last_week or dd.weekday() >= 4:
            return d
    return dates[-1]


def target_as_of(plan: settings.Plan, dates: list[str] | None = None) -> str | None:
    dates = run_dates() if dates is None else dates
    if not dates:
        return None
    return dates[-1] if plan.daily else weekly_anchor(dates)


# ------------------------------------------------------------------ holdings


def clean_ticker(raw: str) -> str:
    t = (raw or "").strip().upper().lstrip("$").replace(".", "-").replace("/", "-")
    if not t or len(t) > 12 or not all(c.isalnum() or c == "-" for c in t):
        raise UserError("Enter a ticker symbol, for example SPY or AAPL.")
    return t


def parse_amount(raw: str) -> float:
    try:
        x = float((raw or "").replace(",", "").replace("$", "").strip())
    except ValueError:
        raise UserError("Enter the amount as a number, for example 25 or 1500.50.") from None
    if not (0 < x <= 1e9) or x != x:
        raise UserError("The amount must be more than zero.")
    return x


def covered_tickers(model: RiskModel | None, fc: dict) -> set[str]:
    return {t for t in fc if model is not None and model.has(t)}


def holdings_hash(rows) -> str:
    text = "|".join(f"{r.ticker}:{r.amount!r}:{r.unit}" for r in sorted(rows, key=lambda r: r.ticker))
    return hashlib.sha256(text.encode()).hexdigest()


# ------------------------------------------------------------------ the calculation


def compute(rows, as_of: str, fc: dict, model: RiskModel) -> dict | None:
    """Portfolio risk for one set of holdings. rows have .ticker, .amount, .unit.
    Returns a plain dict (stored as JSON), or None if nothing can be valued."""
    if not fc:
        return None
    items, uncovered = [], []
    for r in rows:
        if r.ticker == CASH:
            items.append(dict(ticker=CASH, name="Cash", sector="", value=float(r.amount), s5=0.0, s21=0.0))
            continue
        price = model.close.get(r.ticker)
        value = float(r.amount) * price if r.unit == "shares" and price else (float(r.amount) if r.unit == "usd" else None)
        if r.ticker not in fc or not model.has(r.ticker) or value is None:
            uncovered.append(dict(ticker=r.ticker, value=value))
            continue
        f = fc[r.ticker]
        items.append(dict(ticker=r.ticker, name=model.names.get(r.ticker, ""), sector=model.sectors.get(r.ticker, ""),
                          value=value, s5=f[H_WEEK][0], s21=f[H_MONTH][0]))
    total = sum(i["value"] for i in items)
    if not items or total <= 0:
        return None
    w = np.array([i["value"] / total for i in items])
    corr = model.sub([i["ticker"] for i in items])
    any_fc = fc.get(MARKET) or next(iter(fc.values()))
    mults = {h: statistics.median([fc[i["ticker"]][h][1] for i in items if i["ticker"] != CASH] or [any_fc[h][1]])
             for h in (H_WEEK, H_MONTH)}
    out_h = {}
    for h, key in ((H_WEEK, "s5"), (H_MONTH, "s21")):
        pr = risk.portfolio_risk(w, [i[key] for i in items], corr)
        lo, hi = risk.pct_range(pr.sigma, mults[h])
        for i, c in zip(items, pr.contributions):
            i[f"c{h}"] = float(c)
        out_h[str(h)] = dict(
            sigma=pr.sigma, mult90=mults[h], together=pr.sigma_together, unrelated=pr.sigma_unrelated,
            diversification=pr.diversification,
            avg_corr=None if pr.avg_correlation != pr.avg_correlation else pr.avg_correlation,
            lo=lo, hi=hi, annual=risk.annualised(pr.sigma, h),
            market_sigma=fc[MARKET][h][0] if MARKET in fc else None)
    for i, wi in zip(items, w):
        i["weight"] = float(wi)
    items.sort(key=lambda i: -i["c5"])
    unknown_value = any(u["value"] is None for u in uncovered)
    uncovered_value = sum(u["value"] or 0 for u in uncovered)
    s5 = out_h[str(H_WEEK)]["sigma"]
    return dict(as_of=as_of, corr_as_of=model.as_of, value=total,
                coverage=total / (total + uncovered_value) if total + uncovered_value > 0 else 1.0,
                uncovered=[u["ticker"] for u in uncovered], uncovered_unknown_value=unknown_value,
                score=risk.score(s5, H_WEEK), level=risk.level(s5, H_WEEK), holdings=items, h=out_h)


# ------------------------------------------------------------------ portfolios in the database


def list_portfolios(con, user_id: int):
    p = store.portfolios
    return con.execute(sa.select(p).where(p.c.user_id == user_id).order_by(p.c.id)).fetchall()


def get_portfolio(con, user_id: int, portfolio_id: int):
    """Always filtered by the signed-in user, so nobody can open another person's portfolio by guessing its number."""
    p = store.portfolios
    return con.execute(sa.select(p).where(p.c.id == portfolio_id, p.c.user_id == user_id)).first()


def get_holdings(con, portfolio_id: int):
    h = store.holdings
    return con.execute(sa.select(h).where(h.c.portfolio_id == portfolio_id).order_by(h.c.ticker)).fetchall()


def clean_name(raw: str) -> str:
    name = " ".join((raw or "").split())[:60]
    if not name:
        raise UserError("Give the portfolio a name.")
    return name


def create_portfolio(con, user, name: str, now: datetime | None = None) -> int:
    plan = settings.plan(user.plan)
    if len(list_portfolios(con, user.id)) >= plan.max_portfolios:
        raise UserError(f"The {plan.label} plan includes {plan.max_portfolios} "
                        f"portfolio{'' if plan.max_portfolios == 1 else 's'}.")
    return con.execute(sa.insert(store.portfolios).values(
        user_id=user.id, name=clean_name(name), created_at=store.iso(now or store.now()))).inserted_primary_key[0]


def set_holding(con, user, portfolio, ticker_raw: str, amount_raw: str, unit: str) -> str:
    """Add a holding, or replace the amount if the ticker is already there."""
    plan = settings.plan(user.plan)
    ticker = clean_ticker(ticker_raw)
    amount = parse_amount(amount_raw)
    if ticker == CASH:
        unit = "usd"
    elif unit not in ("shares", "usd"):
        raise UserError("Choose shares or dollars.")
    else:
        dates = run_dates()
        fc = forecasts_for(dates[-1]) if dates else {}
        if ticker not in covered_tickers(riskmodel.load(), fc):
            raise UserError(f"{ticker} is not covered. We cover S&P 500 stocks and about 40 major ETFs. "
                            "Use CASH for cash.")
    h = store.holdings
    existing = con.execute(sa.select(h).where(h.c.portfolio_id == portfolio.id, h.c.ticker == ticker)).first()
    if existing:
        con.execute(sa.update(h).where(h.c.id == existing.id).values(amount=amount, unit=unit))
        return ticker
    if len(get_holdings(con, portfolio.id)) >= plan.max_holdings:
        raise UserError(f"The {plan.label} plan includes up to {plan.max_holdings} holdings per portfolio.")
    con.execute(sa.insert(h).values(portfolio_id=portfolio.id, ticker=ticker, amount=amount, unit=unit))
    return ticker


def delete_holding(con, portfolio, holding_id: int) -> None:
    h = store.holdings
    con.execute(sa.delete(h).where(h.c.id == holding_id, h.c.portfolio_id == portfolio.id))


# ------------------------------------------------------------------ snapshots, history, notices


def _snapshot_row(con, portfolio_id: int, as_of: str):
    s = store.snapshots
    return con.execute(sa.select(s).where(s.c.portfolio_id == portfolio_id, s.c.as_of == as_of)).first()


def ensure_snapshot(con, user, portfolio, now: datetime | None = None) -> dict | None:
    """The portfolio's current figures, calculated and saved if they are not already.

    Free plan: uses the last run of the most recent completed week. Pro: the latest
    daily run. Editing holdings recalculates with the same run, so a free
    portfolio cannot be turned into a daily one by re-saving it.
    Returns None when there is nothing to show (no holdings, or no forecast data yet)."""
    plan = settings.plan(user.plan)
    rows = get_holdings(con, portfolio.id)
    model = riskmodel.load()
    as_of = target_as_of(plan)
    if not rows or model is None or as_of is None:
        return None
    hh = holdings_hash(rows)
    have = _snapshot_row(con, portfolio.id, as_of)
    if have is not None and have.holdings_hash == hh:
        return json.loads(have.detail)
    result = compute(rows, as_of, forecasts_for(as_of), model)
    if result is None:
        return None
    s = store.snapshots
    values = dict(portfolio_id=portfolio.id, as_of=as_of, holdings_hash=hh, score=result["score"],
                  value=result["value"], sigma5=result["h"]["5"]["sigma"], sigma21=result["h"]["21"]["sigma"],
                  detail=json.dumps(result), created_at=store.iso(now or store.now()))
    try:
        with con.begin_nested():
            if have is not None:
                con.execute(sa.update(s).where(s.c.id == have.id).values(**values))
            else:
                con.execute(sa.insert(s).values(**values))
    except IntegrityError:               # another request saved the same snapshot a moment ago
        return result
    if plan.alerts and portfolio.alerts_enabled:
        check_alert(con, portfolio, as_of, hh, values["sigma5"], now)
    return result


def check_alert(con, portfolio, as_of: str, hh: str, sigma_now: float, now: datetime | None = None) -> bool:
    """Raise a notice if the estimated 1-week swing moved by more than the portfolio's
    threshold compared with the earliest estimate from the previous 7 days.

    Only estimates made with the same holdings are compared, so editing a
    portfolio never triggers a notice. At most one notice per direction per week."""
    s, a = store.snapshots, store.alerts
    since = (date.fromisoformat(as_of) - timedelta(days=settings.ALERT_LOOKBACK_DAYS)).isoformat()
    ref = con.execute(sa.select(s).where(s.c.portfolio_id == portfolio.id, s.c.holdings_hash == hh,
                                         s.c.as_of >= since, s.c.as_of < as_of).order_by(s.c.as_of)).first()
    if ref is None or ref.sigma5 <= 0:
        return False
    change = sigma_now / ref.sigma5 - 1
    if abs(change) * 100 < portfolio.alert_threshold:
        return False
    direction = "up" if change > 0 else "down"
    recent = con.execute(sa.select(a.c.id).where(a.c.portfolio_id == portfolio.id, a.c.direction == direction,
                                                 a.c.as_of > since)).first()
    if recent is not None:
        return False
    try:
        with con.begin_nested():
            con.execute(sa.insert(a).values(portfolio_id=portfolio.id, as_of=as_of, from_as_of=ref.as_of,
                                            direction=direction, sigma_from=ref.sigma5, sigma_to=sigma_now,
                                            created_at=store.iso(now or store.now())))
    except IntegrityError:
        return False
    return True


def history(con, portfolio_id: int) -> list:
    s = store.snapshots
    return con.execute(sa.select(s.c.as_of, s.c.score, s.c.value, s.c.sigma5, s.c.sigma21, s.c.holdings_hash)
                       .where(s.c.portfolio_id == portfolio_id).order_by(s.c.as_of)).fetchall()


def previous_snapshot(con, portfolio_id: int, as_of: str):
    s = store.snapshots
    return con.execute(sa.select(s).where(s.c.portfolio_id == portfolio_id, s.c.as_of < as_of)
                       .order_by(s.c.as_of.desc())).first()


def user_alerts(con, user_id: int, unread_only: bool = False, limit: int = 20) -> list:
    a, p = store.alerts, store.portfolios
    q = (sa.select(a, p.c.name.label("portfolio_name")).join(p, p.c.id == a.c.portfolio_id)
         .where(p.c.user_id == user_id).order_by(a.c.as_of.desc(), a.c.id.desc()).limit(limit))
    if unread_only:
        q = q.where(a.c.read_at.is_(None))
    return con.execute(q).fetchall()


def mark_alert_read(con, user_id: int, alert_id: int, now: datetime | None = None) -> None:
    a, p = store.alerts, store.portfolios
    mine = sa.select(p.c.id).where(p.c.user_id == user_id)
    con.execute(sa.update(a).where(a.c.id == alert_id, a.c.portfolio_id.in_(mine))
                .values(read_at=store.iso(now or store.now())))


def refresh_all(now: datetime | None = None) -> dict:
    """Recalculate every portfolio against the newest run it is entitled to.
    Run after the daily job so history builds up and notices are raised even
    when nobody opens the app."""
    done = skipped = 0
    with store.engine().begin() as con:
        for user in con.execute(sa.select(store.users)).fetchall():
            for p in list_portfolios(con, user.id):
                if ensure_snapshot(con, user, p, now) is None:
                    skipped += 1
                else:
                    done += 1
    return dict(refreshed=done, skipped=skipped)


# ------------------------------------------------------------------ market page

_market_cache: dict = {}


def market_overview() -> dict | None:
    """Figures for the public market risk page, from the latest logged run. Same for everyone."""
    dates = run_dates()
    if not dates:
        return None
    model = riskmodel.load()
    _, mtime = _ledger()
    key = (str(config.LEDGER_PATH), mtime, model.as_of if model else None)
    if key in _market_cache:
        return _market_cache[key]
    as_of = dates[-1]
    fc = forecasts_for(as_of)
    week_ago = dates[-6] if len(dates) >= 6 else None      # 5 trading days earlier
    fc_prev = forecasts_for(week_ago) if week_ago else {}

    def row(ticker, label):
        if ticker not in fc:
            return None
        (s5, m5), (s21, m21) = fc[ticker][H_WEEK], fc[ticker][H_MONTH]
        prev = fc_prev.get(ticker, {}).get(H_WEEK)
        return dict(ticker=ticker, label=label, sigma5=s5, sigma21=s21, range5=risk.pct_range(s5, m5),
                    range21=risk.pct_range(s21, m21), annual=risk.annualised(s5, H_WEEK),
                    level=risk.level(s5, H_WEEK), score=risk.score(s5, H_WEEK),
                    change=(s5 / prev[0] - 1) * 100 if prev else None)

    funds = [r for r in (row(t, l) for t, l in KEY_FUNDS) if r]
    sectors = sorted((r for r in (row(t, l) for t, l in SECTOR_FUNDS) if r), key=lambda r: -r["sigma5"])
    stocks = [t for t in fc if model is None or model.kinds.get(t, "stock") == "stock"]
    s_now = np.array([fc[t][H_WEEK][0] for t in stocks]) if stocks else np.array([])
    both = [t for t in stocks if t in fc_prev]
    rose = (sum(fc[t][H_WEEK][0] > fc_prev[t][H_WEEK][0] for t in both) / len(both) * 100) if both else None
    out = dict(
        as_of=as_of, week_ago=week_ago, n_runs=len(dates), market=row(MARKET, "S&P 500 (SPY)"),
        funds=funds, sectors=sectors, n_stocks=len(stocks),
        stock_median=float(np.median(s_now)) if len(s_now) else None,
        stock_p10=float(np.quantile(s_now, 0.1)) if len(s_now) else None,
        stock_p90=float(np.quantile(s_now, 0.9)) if len(s_now) else None,
        share_rose=rose,
        spy_history=ticker_history([MARKET]).get(MARKET, []),
        avg_corr=model.avg_corr if model else None, avg_corr_short=model.avg_corr_short if model else None,
        corr_as_of=model.as_of if model else None)
    _market_cache.clear()
    _market_cache[key] = out
    return out
