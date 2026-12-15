"""Turn a portfolio's numbers into plain-English sentences.

Wording rules (legal guardrails, checked by tests):
- Describe estimates. Never tell the reader what to do: no "you should", no
  suggestion to buy, sell, hold, rebalance or change an allocation.
- Say how uncertain the figures are, every time ranges are mentioned.
- Never suggest the model can predict the market.
"""
from __future__ import annotations

import math

from .service import H_MONTH, H_WEEK


def pct(x: float, digits: int = 1) -> str:
    return f"{x:.{digits}f}%"


def swing(sigma: float) -> str:
    """Typical move as plus-or-minus percent."""
    return f"±{math.expm1(sigma) * 100:.1f}%"


def money(x: float) -> str:
    a = abs(x)
    s = f"${a:,.0f}" if a >= 100 else f"${a:,.2f}"
    return ("−" if x < 0 else "") + s


def signed(x: float, digits: int = 1) -> str:
    return f"{x:+.{digits}f}%".replace("-", "−")


def signed_money(x: float) -> str:
    return ("+" if x > 0 else "") + money(x)


def date_words(s: str) -> str:
    y, m, d = (int(p) for p in s.split("-"))
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{months[m - 1]} {d}, {y}"


def change_words(now: float, before: float) -> str:
    c = (now / before - 1) * 100 if before > 0 else 0.0
    if abs(c) < 5:
        return "little changed"
    return f"{'up' if c > 0 else 'down'} about {abs(c):.0f}%"


def headline(r: dict) -> list[str]:
    """The basic picture. Shown on every plan."""
    v, w, m = r["value"], r["h"][str(H_WEEK)], r["h"][str(H_MONTH)]
    out = [
        f"Based on forecasts logged after the market close on {date_words(r['as_of'])}, the estimated typical "
        f"move of this portfolio over the next week is about {swing(w['sigma'])}, or roughly "
        f"{money(v * math.expm1(w['sigma']))} either way. Over the next month it is about {swing(m['sigma'])} "
        f"({money(v * math.expm1(m['sigma']))}).",
        "\"Typical\" means that, if the estimate is right, about two weeks out of three would see a smaller "
        "move than this and about one in three a larger one. It describes the size of moves, not their "
        "direction.",
    ]
    if w.get("market_sigma"):
        ratio = w["sigma"] / w["market_sigma"]
        if ratio >= 1.1:
            cmp = f"about {ratio:.1f} times the estimate"
        elif ratio <= 0.9:
            cmp = f"about {ratio * 100:.0f}% of the estimate"
        else:
            cmp = "about the same as the estimate"
        out.append(f"For comparison, that is {cmp} for the S&P 500 fund SPY over the same week "
                   f"({swing(w['market_sigma'])}).")
    return out


def diversification(r: dict) -> list[str]:
    w = r["h"][str(H_WEEK)]
    risky = [h for h in r["holdings"] if h["s5"] > 0]
    if len(risky) < 2:
        return ["With a single holding that moves, there is no diversification effect to measure: "
                "the portfolio estimate is that holding's estimate, scaled by its share of the portfolio."]
    out = [
        f"If every holding moved in lockstep, the one-week estimate would be {swing(w['together'])}. Over the "
        f"past year these holdings have not moved perfectly together, which brings the estimate down by about "
        f"{w['diversification'] * 100:.0f}% to {swing(w['sigma'])}.",
        "That reduction is based on the past year. In market sell-offs most investments tend to fall together, "
        "so the reduction can shrink or vanish when markets are under stress.",
    ]
    if w.get("avg_corr") is not None:
        c = w["avg_corr"]
        word = ("very closely" if c >= 0.7 else "fairly closely" if c >= 0.45 else
                "loosely" if c >= 0.2 else "almost independently")
        out.append(f"On a scale where 1 means always moving together and 0 means unrelated, the holdings "
                   f"here have averaged {c:.2f}: they have moved {word} together.")
    return out


def concentration(r: dict) -> list[str]:
    risky = [h for h in r["holdings"] if h["c5"] > 0]
    if not risky:
        return []
    top = risky[0]
    out = [f"{top['ticker']} is {pct(top['weight'] * 100, 0)} of the portfolio's value and accounts for about "
           f"{pct(top['c5'] * 100, 0)} of its estimated one-week risk, the largest share of any holding."]
    if len(risky) >= 3:
        three = sum(h["c5"] for h in risky[:3]) * 100
        names = ", ".join(h["ticker"] for h in risky[:3])
        out.append(f"The three largest sources of estimated risk ({names}) account for about {three:.0f}% of it.")
    return out


def ranges(r: dict) -> list[str]:
    """90% ranges. Pro plan."""
    v, w, m = r["value"], r["h"][str(H_WEEK)], r["h"][str(H_MONTH)]
    return [
        f"Estimated 90% range for the next week: {signed(w['lo'])} to {signed(w['hi'])} "
        f"({signed_money(v * w['lo'] / 100)} to {signed_money(v * w['hi'] / 100)}). For the next month: "
        f"{signed(m['lo'])} to {signed(m['hi'])} ({signed_money(v * m['lo'] / 100)} to "
        f"{signed_money(v * m['hi'] / 100)}).",
        f"Read it this way: if the estimate is right, about 9 weeks in 10 would land inside the weekly range, "
        f"and about 1 week in 20 would bring a loss larger than {money(abs(v * w['lo'] / 100))}. This is not "
        "a worst case. Losses can be larger than the range, and during market shocks they have been.",
        "The width of the range comes from how single stocks and funds have behaved around our forecasts. "
        "It has been checked for whole portfolios only in a backtest, not yet with live results.",
    ]


def change(r: dict, prev, same_holdings: bool) -> list[str]:
    if prev is None:
        return ["This is the first estimate saved for this portfolio, so there is nothing to compare it with yet."]
    now = r["h"][str(H_WEEK)]["sigma"]
    words = change_words(now, prev.sigma5)
    s = (f"At the previous update ({date_words(prev.as_of)}) the one-week estimate was {swing(prev.sigma5)}. "
         f"It is now {swing(now)}, {words}.")
    if not same_holdings:
        s += " The holdings were different then, so part of the difference comes from that edit."
    return [s]


def coverage(r: dict) -> list[str]:
    if not r["uncovered"]:
        return []
    names = ", ".join(r["uncovered"])
    if r.get("uncovered_unknown_value"):
        return [f"Not covered by our forecasts and left out of every figure on this page: {names}."]
    return [f"Not covered by our forecasts and left out: {names}. The figures describe the other "
            f"{pct(r['coverage'] * 100, 0)} of the portfolio by value."]


def alert_text(a) -> str:
    c = abs(a.sigma_to / a.sigma_from - 1) * 100
    verb = "rose" if a.direction == "up" else "fell"
    return (f"The estimated one-week swing of {a.portfolio_name} {verb} about {c:.0f}%, from {swing(a.sigma_from)} "
            f"on {date_words(a.from_as_of)} to {swing(a.sigma_to)} on {date_words(a.as_of)}.")


def market(o: dict) -> list[str]:
    """Sentences for the public market risk page."""
    m = o["market"]
    out = []
    if m:
        out.append(f"For the S&P 500 fund SPY, the estimated typical move over the next week is about "
                   f"{swing(m['sigma5'])}, and over the next month about {swing(m['sigma21'])}. On our fixed "
                   f"scale that is \"{m['level'].lower()}\" ({m['score']} out of 100).")
        if m["change"] is not None:
            c = m["change"]
            how = "little changed from" if abs(c) < 5 else f"{'up' if c > 0 else 'down'} about {abs(c):.0f}% from"
            out.append(f"The one-week estimate is {how} five trading days earlier ({date_words(o['week_ago'])}).")
    if o["stock_median"] is not None:
        out.append(f"Across {o['n_stocks']} S&P 500 stocks, the middle stock has an estimated typical one-week "
                   f"move of {swing(o['stock_median'])}. Nine in ten fall between {swing(o['stock_p10'])} "
                   f"and {swing(o['stock_p90'])}.")
    if o["share_rose"] is not None:
        out.append(f"Compared with five trading days earlier, the estimate rose for {o['share_rose']:.0f}% of "
                   "those stocks and fell for the rest.")
    if o["avg_corr"] is not None and o["avg_corr"] == o["avg_corr"]:
        a, b = o["avg_corr"], o["avg_corr_short"]
        s = (f"How much stocks move together: over the past year the average pair of S&P 500 stocks had a "
             f"correlation of {a:.2f} (1 means always together, 0 means unrelated).")
        if b == b:
            if b > a + 0.05:
                s += f" Over the last three months it was {b:.2f}: stocks have been moving together more than usual, which makes spreading money across stocks less effective at damping swings."
            elif b < a - 0.05:
                s += f" Over the last three months it was {b:.2f}: stocks have been moving more independently than usual."
            else:
                s += f" Over the last three months it was {b:.2f}, about the same."
        out.append(s)
    return out
