"""The weekly market risk recap: a short public post, written automatically every Friday.

    python -m tremor.recap                 # write any recap that is due, then list them
    python -m tremor.recap --list          # list the recaps already written

What it says, always in the same order and the same words for every reader:
1. the estimated risk level of the broad US stock market and whether it is higher,
   lower or about the same as a week earlier;
2. which sector funds and major ETFs had the biggest changes in expected swings;
3. how the forecasts whose windows ended this week scored, good or bad;
4. a short "how to read this" note.

Publishing day: Friday, after the daily job logs that day's forecasts. By then the
week's last forecasts and the week's scored results are all in the ledger, and the
recap is ready for weekend reading. If Friday is a market holiday there is no Friday
run, so the recap for that week is written once the next market open has passed
(in practice with Monday's run). It keeps the Friday date either way.

Rules that keep the recap honest and impersonal:
- It is computed only from the forecast ledger, with nothing typed by hand, and only
  from data dated on or before the Friday it covers. Running it again on the same
  ledger gives exactly the same text.
- It describes the size of expected swings, never their direction. No advice wording,
  no returns, no "you". tests/test_recap.py checks the wording.
- Once written, a recap is never changed. It is stored in the ledger file in its own
  table, which (like the rest of the ledger) rejects UPDATE and DELETE, together with
  a SHA-256 fingerprint of its contents. The pages are re-drawn from the stored copy,
  so a later change to this code cannot rewrite an old recap's numbers or sentences.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import datetime, timedelta

import pandas as pd

from . import config, ledger, live
from .webapp import risk

FORMAT_VERSION = 1
H_WEEK, H_MONTH = 5, 21
MARKET = "SPY"
SAME_BAND = 0.05        # a change in expected swing smaller than 5% counts as "about the same"
N_MISSES = 5            # how many of the largest range breaks to list

SECTOR_FUNDS = {
    "XLK": "Technology", "XLF": "Financials", "XLE": "Energy", "XLV": "Health care",
    "XLY": "Consumer discretionary", "XLP": "Consumer staples", "XLI": "Industrials",
    "XLU": "Utilities", "XLB": "Materials", "XLRE": "Real estate", "XLC": "Communication services",
}
OTHER_FUNDS = {
    "SPY": "S&P 500", "VOO": "S&P 500", "IVV": "S&P 500", "VTI": "Total US stock market",
    "QQQ": "Nasdaq-100", "IWM": "US small companies (Russell 2000)", "DIA": "Dow Jones Industrial Average",
    "VEA": "Developed markets outside the US", "EFA": "Developed markets outside the US",
    "VWO": "Emerging markets", "EEM": "Emerging markets",
    "TLT": "Long-term US Treasury bonds", "IEF": "Medium-term US Treasury bonds",
    "SHY": "Short-term US Treasury bonds", "AGG": "US investment-grade bonds", "BND": "US investment-grade bonds",
    "LQD": "Investment-grade corporate bonds", "HYG": "High-yield corporate bonds",
    "TIP": "Inflation-protected Treasury bonds", "GLD": "Gold", "SLV": "Silver", "USO": "Crude oil",
    "VNQ": "US real estate", "ARKK": "ARK Innovation", "SMH": "Semiconductors",
    "SCHD": "US dividend stocks", "VIG": "Dividend growth stocks", "VUG": "US growth stocks",
    "VTV": "US value stocks",
}
N_OTHER = 3             # biggest increases and decreases shown among the other major funds

RECAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS recaps (
    week_end       TEXT PRIMARY KEY,       -- the Friday the recap covers (YYYY-MM-DD)
    created_at     TEXT NOT NULL,          -- UTC time it was written
    as_of          TEXT NOT NULL,          -- market close of the latest forecasts it uses
    method_version TEXT NOT NULL,
    code_version   TEXT NOT NULL,
    payload        TEXT NOT NULL,          -- the recap itself: canonical JSON
    payload_sha256 TEXT NOT NULL
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS recaps_no_update BEFORE UPDATE ON recaps
BEGIN SELECT RAISE(ABORT, 'recaps are append-only: a published recap cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS recaps_no_delete BEFORE DELETE ON recaps
BEGIN SELECT RAISE(ABORT, 'recaps are append-only: a published recap cannot be deleted'); END;
"""


def ensure_table(con) -> None:
    con.executescript(RECAP_SCHEMA)


# ------------------------------------------------------------------ dates


def week_end(d) -> str:
    """The Friday of the Monday-to-Sunday week that contains `d`."""
    x = pd.Timestamp(d).date()
    return str(x + timedelta(days=4 - x.weekday()))


def week_start(friday: str) -> str:
    return str(pd.Timestamp(friday).date() - timedelta(days=4))


def long_date(s: str) -> str:
    d = pd.Timestamp(s)
    return f"{d:%B} {d.day}, {d.year}"


# ------------------------------------------------------------------ small helpers


def _r(x, digits=4):
    return None if x is None or not math.isfinite(float(x)) else round(float(x), digits)


def _signed(x: float, digits=1) -> str:
    return (f"{x:+.{digits}f}%").replace("-", "−")


def _plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


def _range(sigma: float, mult: float) -> list[float]:
    return [round((math.exp(-mult * sigma) - 1) * 100, 2), round((math.exp(mult * sigma) - 1) * 100, 2)]


def _direction(change: float | None) -> str:
    if change is None:
        return "none"
    if change > SAME_BAND:
        return "higher"
    if change < -SAME_BAND:
        return "lower"
    return "same"


def _fund(row, prev_row, name: str) -> dict:
    s5, m5 = float(row[(H_WEEK, "sigma")]), float(row[(H_WEEK, "mult90")])
    out = dict(ticker=row.name, name=name, score=risk.score(s5, H_WEEK), level=risk.level(s5, H_WEEK),
               range_week=_range(s5, m5), change=None, prev_score=None, prev_level=None)
    if (H_MONTH, "sigma") in row.index and pd.notna(row[(H_MONTH, "sigma")]):
        out["range_month"] = _range(float(row[(H_MONTH, "sigma")]), float(row[(H_MONTH, "mult90")]))
    if prev_row is not None and pd.notna(prev_row[(H_WEEK, "sigma")]):
        ps = float(prev_row[(H_WEEK, "sigma")])
        out.update(change=_r(s5 / ps - 1, 4), prev_score=risk.score(ps, H_WEEK), prev_level=risk.level(ps, H_WEEK))
    return out


# ------------------------------------------------------------------ the recap


def build(fc: pd.DataFrame, friday: str) -> dict | None:
    """The recap for the week ending `friday`, from on-time ledger forecasts (with outcomes).

    Uses only forecasts made on or before `friday` and outcomes whose window ended on
    or before it, so the result does not depend on when it is computed.
    Returns None if no forecasts were logged that week.
    """
    monday = week_start(friday)
    fc = fc[(fc["on_time"] == 1) & (fc["as_of"] <= friday)]
    head = fc[fc["model"] == live.HEADLINE]
    week_days = sorted(head.loc[head["as_of"] >= monday, "as_of"].unique())
    if not week_days:
        return None
    as_of = week_days[-1]
    # Compare with the last run of an earlier week. In the very first week of tracking there
    # is none, so compare with that week's first run instead, and say so.
    earlier = sorted(head.loc[head["as_of"] < monday, "as_of"].unique())
    if earlier:
        prev_as_of, ref, ref_short = earlier[-1], "a week earlier", "a week earlier"
    elif len(week_days) > 1:
        prev_as_of, ref, ref_short = week_days[0], f"at the first run, on {long_date(week_days[0])}", "the first run"
    else:
        prev_as_of, ref, ref_short = None, None, None

    def wide(day):
        d = head[head["as_of"] == day]
        return d.pivot_table(index="ticker", columns="horizon", values=["sigma", "mult90"]).swaplevel(axis=1)

    cur = wide(as_of)
    prev = wide(prev_as_of) if prev_as_of else None

    def prev_row(t):
        return prev.loc[t] if prev is not None and t in prev.index else None

    rec = dict(format=FORMAT_VERSION, week_start=monday, week_end=friday, as_of=as_of, prev_as_of=prev_as_of, ref=ref, ref_short=ref_short,
               method_version=str(head.loc[head["as_of"] == as_of, "method_version"].iloc[0]),
               n_tickers=int(len(cur)), n_runs_week=len(week_days))

    # 1. the broad market
    market = _fund(cur.loc[MARKET], prev_row(MARKET), OTHER_FUNDS[MARKET]) if MARKET in cur.index else None
    if market is not None:
        market["direction"] = _direction(market["change"])
    rec["market"] = market

    # breadth: how many stocks and funds have larger or smaller expected swings than a week ago
    if prev is not None:
        both = cur.index.intersection(prev.index)
        ch = cur.loc[both, (H_WEEK, "sigma")] / prev.loc[both, (H_WEEK, "sigma")] - 1
        rec["breadth"] = dict(n=int(len(ch)), higher=int((ch > SAME_BAND).sum()), lower=int((ch < -SAME_BAND).sum()),
                              median_change=_r(float(ch.median()), 4) if len(ch) else None)
    else:
        rec["breadth"] = None

    # 2. sector funds (all of them) and the largest changes among other major funds
    sectors = [_fund(cur.loc[t], prev_row(t), n) for t, n in SECTOR_FUNDS.items() if t in cur.index]
    # biggest increase first; with nothing to compare against, highest risk score first
    sectors.sort(key=lambda f: (-(f["change"] if f["change"] is not None else 0), -f["score"], f["ticker"]))
    rec["sectors"] = sectors
    others = [_fund(cur.loc[t], prev_row(t), n) for t, n in OTHER_FUNDS.items()
              if t in cur.index and t != MARKET and t in config.ETFS]
    changed = [f for f in others if f["change"] is not None]
    up = sorted([f for f in changed if f["change"] > 0], key=lambda f: (-f["change"], f["ticker"]))[:N_OTHER]
    down = sorted([f for f in changed if f["change"] < 0], key=lambda f: (f["change"], f["ticker"]))[:N_OTHER]
    rec["funds_up"], rec["funds_down"] = up, down

    # 3. how the forecasts whose windows ended this week scored
    rec["scored"] = [_scored(fc, monday, friday, h) for h in (H_WEEK, H_MONTH)]
    rec["to_date"] = _to_date(fc, friday)

    rec["summary"] = summary_sentences(rec)
    rec["title"] = f"Weekly market risk recap: week ending {long_date(friday)}"
    rec["description"] = description(rec)
    return rec


def _scored(fc: pd.DataFrame, monday: str, friday: str, h: int) -> dict:
    d = fc[(fc["horizon"] == h) & (fc["status"] == "scored") & (fc["end_date"] >= monday) & (fc["end_date"] <= friday)]
    head = d[d["model"] == live.HEADLINE]
    out = dict(horizon=h, n=int(len(head)), n_days=int(head["as_of"].nunique()))
    if head.empty:
        return out
    inside = int(head["inside90"].sum())
    out.update(inside=inside, outside=int(len(head) - inside), coverage=_r(inside / len(head) * 100, 2),
               first=str(head["as_of"].min()), last=str(head["as_of"].max()))
    keys = head.set_index(["as_of", "ticker"]).index
    for m in ("garch", "naive"):
        g = d[d["model"] == m].set_index(["as_of", "ticker"]).reindex(keys)
        if g["inside90"].notna().all():
            out[f"coverage_{m}"] = _r(g["inside90"].mean() * 100, 2)
            if m == "garch":
                q_head, q_g = float(head["qlike"].mean()), float(g["qlike"].mean())
                out["error_vs_garch"] = _r(q_head / q_g - 1, 4) if q_g else None
    misses = head[head["inside90"] == 0].copy()
    if len(misses):
        misses["excess"] = misses["realized_ret"].abs() / (misses["mult90"] * misses["sigma"])
        misses = misses.sort_values(["excess", "ticker"], ascending=[False, True]).head(N_MISSES)
        out["misses"] = [dict(ticker=r.ticker, as_of=r.as_of, end_date=r.end_date, range=_range(r.sigma, r.mult90),
                              actual=round((math.exp(r.realized_ret) - 1) * 100, 2),
                              times=round(float(r.excess), 2)) for r in misses.itertuples()]
    return out


def _to_date(fc: pd.DataFrame, friday: str) -> dict:
    d = fc[(fc["horizon"] == H_WEEK) & (fc["status"] == "scored") & (fc["end_date"] <= friday)
           & (fc["model"] == live.HEADLINE)]
    if d.empty:
        return dict(n=0)
    return dict(n=int(len(d)), n_days=int(d["as_of"].nunique()), coverage=_r(d["inside90"].mean() * 100, 2),
                first=str(d["as_of"].min()))


# ------------------------------------------------------------------ words


def summary_sentences(rec: dict) -> list[str]:
    """The plain-English summary, stored with the recap so its wording never changes later."""
    out = []
    m = rec["market"]
    if m:
        s = (f"At the close of {long_date(rec['as_of'])}, the estimated risk level of the broad US stock market "
             f"(the S&P 500 fund SPY) was {m['level'].lower()}, with a risk score of {m['score']} out of 100.")
        out.append(s)
        if m["direction"] == "none":
            out.append("Tracking has only just started, so there is no earlier figure to compare with yet.")
        else:
            word = {"higher": "larger than", "lower": "smaller than", "same": "about the same as"}[m["direction"]]
            out.append(f"Its expected one-week swing was {word} {rec['ref']} ({_signed(m['change'] * 100)} in size), "
                       f"when the score was {m['prev_score']}.")
        lo, hi = m["range_week"]
        out.append(f"The estimated 90% range for SPY's price change over the next five trading days was "
                   f"{_signed(lo)} to {_signed(hi)}. About one week in ten, the real move falls outside such a range.")
    b = rec.get("breadth")
    if b and b["n"]:
        out.append(f"Across the {b['n']:,} stocks and funds we cover, {b['higher']:,} had a larger expected "
                   f"one-week swing than {rec['ref']} and {b['lower']:,} a smaller one "
                   "(changes under 5% count as unchanged).")
    w = rec["scored"][0]
    if w["n"]:
        out.append(f"Of the {w['n']:,} one-week forecasts whose window ended this week, "
                   f"{w['inside']:,} ({w['coverage']:.1f}%) landed inside their 90% range. The target is 90%.")
    else:
        out.append("No one-week forecasts finished their window this week, so there is nothing to score yet.")
    return out


def description(rec: dict) -> str:
    m = rec["market"]
    head = f"Week ending {long_date(rec['week_end'])}: "
    if m:
        head += f"US stock market risk {m['level'].lower()} ({m['score']}/100"
        if m["direction"] != "none":
            word = {"higher": "higher than", "lower": "lower than", "same": "about the same as"}[m["direction"]]
            head += f", {word} {rec['ref_short']}"
        head += "). "
    return head + ("Sector and ETF swing changes, how last week's forecasts scored, "
                   "and how to read it, in plain English.")


def scoring_sentences(s: dict) -> list[str]:
    """Plain-English result for one horizon's scored forecasts. Stored per recap via the payload."""
    label = "one-week" if s["horizon"] == H_WEEK else "one-month"
    if not s["n"]:
        return [f"No {label} forecasts finished their window this week."]
    out = [f"{s['inside']:,} of {s['n']:,} {label} forecasts ({s['coverage']:.1f}%) landed inside their 90% range, "
           f"and {s['outside']:,} did not. The target is 90%."]
    if "coverage_garch" in s:
        out.append(f"On the same stocks and funds, the GARCH benchmark's ranges held {s['coverage_garch']:.1f}% "
                   f"of the time and the naive baseline's {s.get('coverage_naive', float('nan')):.1f}%.")
    if s.get("error_vs_garch") is not None:
        e = s["error_vs_garch"] * 100
        out.append(f"Our headline forecast's average error was {abs(e):.1f}% "
                   f"{'lower' if e < 0 else 'higher'} than GARCH's.")
    out.append(f"These forecasts come from {_plural(s['n_days'], 'day')} of runs. Stocks tend to move together, "
               "so a single week says little about accuracy: one market-wide shock can push many moves outside "
               "their ranges at once. The scorecard gives the long-run picture.")
    return out


def finalize(rec: dict) -> dict:
    """Attach the scoring sentences, so every word on the page is frozen in the payload."""
    for s in rec["scored"]:
        s["text"] = scoring_sentences(s)
    return rec


# ------------------------------------------------------------------ storage


def canonical(rec: dict) -> str:
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def existing(con) -> set[str]:
    ensure_table(con)
    return {w for (w,) in con.execute("SELECT week_end FROM recaps")}


def due(fc: pd.DataFrame, done: set[str], now: datetime) -> list[str]:
    """Weeks whose recap can be written now: the Friday run is in, or the market has
    reopened after that Friday (so a Friday run can no longer arrive on time)."""
    days = sorted(fc.loc[fc["on_time"] == 1, "as_of"].unique())
    out = []
    for fri in sorted({week_end(d) for d in days}):
        if fri in done:
            continue
        if fri in days or now >= ledger.deadline_for(fri):
            out.append(fri)
    return out


def publish_due(con, now: datetime | None = None, code_version: str = "unknown") -> list[str]:
    """Write every recap that is due and not yet written. Returns the weeks written."""
    now = now or ledger.utc_now()
    done = existing(con)
    fc = ledger.read_forecasts(con, on_time_only=True)
    written = []
    for fri in due(fc, done, now):
        rec = build(fc, fri)
        if rec is None:
            continue
        text = canonical(finalize(rec))
        with con:
            con.execute("INSERT INTO recaps (week_end, created_at, as_of, method_version, code_version, payload,"
                        " payload_sha256) VALUES (?,?,?,?,?,?,?)",
                        (fri, ledger.iso(now), rec["as_of"], rec["method_version"], code_version, text,
                         hashlib.sha256(text.encode()).hexdigest()))
        written.append(fri)
    return written


def read_all(con) -> list[dict]:
    """Every stored recap, newest first, each with its stored payload and fingerprint."""
    ensure_table(con)
    out = []
    for w, created, sha, text in con.execute(
            "SELECT week_end, created_at, payload_sha256, payload FROM recaps ORDER BY week_end DESC"):
        rec = json.loads(text)
        rec.update(created_at=created, sha256=sha,
                   verified=hashlib.sha256(text.encode()).hexdigest() == sha)
        out.append(rec)
    return out


# ------------------------------------------------------------------ pages


def pages(recaps: list[dict], Page) -> list:
    """Site pages: the archive index plus one page per week (newest first in `recaps`)."""
    from . import site
    name = config.SITE_NAME
    out = [Page("/recap/", f"Weekly market risk recap archive | {name}",
                "A plain-English recap of US stock market risk every Friday: how large expected swings are, "
                "which sectors and funds changed most, and how our forecasts scored.",
                "recap_index.html", recaps=recaps)]
    for i, r in enumerate(recaps):
        newer = recaps[i - 1] if i > 0 else None
        older = recaps[i + 1] if i + 1 < len(recaps) else None
        out.append(Page(f"/recap/{r['week_end']}/", f"{r['title']} | {name}", r["description"],
                        "recap.html", recap=r, newer=newer, older=older, published=site.f_ts(r["created_at"])))
    return out


def write_feed(out_dir, env, recaps: list[dict], now: datetime) -> None:
    """An Atom feed of the latest recaps at /recap/feed.xml (feed readers, email tools)."""
    path = out_dir / "recap" / "feed.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(env.get_template("recap_feed.xml").render(
        recaps=recaps[:20], updated=recaps[0]["created_at"] if recaps else ledger.iso(now)), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--list", action="store_true", help="only list the recaps already written")
    a = ap.parse_args()
    with ledger.connect() as con:
        if not a.list:
            from .daily import code_version
            print("written:", publish_due(con, code_version=code_version()) or "none due")
        for r in read_all(con):
            print(r["week_end"], r["created_at"], r["sha256"][:16], "ok" if r["verified"] else "FINGERPRINT MISMATCH")


if __name__ == "__main__":
    main()
