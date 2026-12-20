"""Read a list of holdings from a brokerage export or a pasted list.

Two kinds of input are understood:

1. A table with a header row, such as the "positions" CSV that most US brokers
   let you download (Fidelity, Schwab, Vanguard, E*TRADE and others). We look
   for a symbol column plus at least one of: a share count, a market value or a
   percentage weight. Lines above the header (account names, dates) and below
   the table (totals, disclaimers) are skipped.
2. A plain list, one holding per line, such as
       AAPL 10          (10 shares, or 10 dollars if the user says plain numbers are dollars)
       MSFT $2,500      (a dollar value)
       SPY 40%          (a weight)

This module only reads text. It never touches the database and never decides
whether a ticker is covered: `service.import_preview` does that. Nothing the
user uploads is stored: only the holdings that come out of it, and only after
the user confirms them.
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field

import sqlalchemy as sa

from . import riskmodel, service, settings, store
from .riskmodel import CASH
from .service import UserError, clean_ticker

MAX_BYTES = 256 * 1024          # a positions export with a few hundred lines is far smaller
MAX_LINES = 3000
DEFAULT_WEIGHT_TOTAL = 10_000.0

# Header names, compared after lower-casing, dropping anything in brackets and
# squeezing punctuation to single spaces (so "Qty (Quantity)" becomes "qty").
TICKER_HEADERS = {"symbol", "ticker", "ticker symbol", "symbol cusip", "security symbol", "stock symbol", "sym",
                  "investment symbol", "fund symbol", "holding", "security id"}
SHARE_HEADERS = {"quantity", "qty", "shares", "share quantity", "shares held", "quantity held", "units", "position",
                 "shares owned", "number of shares", "no of shares"}
VALUE_HEADERS = {"current value", "market value", "mkt val", "value", "total value", "market val", "position value",
                 "current market value", "value usd", "marketvalue", "balance", "total market value", "amount"}
WEIGHT_HEADERS = {"weight", "%", "% of account", "percent of account", "% of acct", "allocation", "% of portfolio",
                  "percent of portfolio", "portfolio %", "percent", "% of total", "weight %", "pct", "% of holdings",
                  "percentage", "% of assets", "% of positions", "portfolio weight", "allocation %"}

# Lines in an export that are not holdings.
TOTAL_LABELS = {"TOTAL", "ACCOUNT TOTAL", "TOTALS", "GRAND TOTAL", "PENDING ACTIVITY", "PENDING-ACTIVITY",
                "POSITIONS TOTAL", "TOTAL ACCOUNT VALUE"}
# Cash and money market sweep funds. Their price barely moves, so they are counted as cash.
CASH_LABELS = {"CASH", "CASH & CASH INVESTMENTS", "CASH AND CASH INVESTMENTS", "CASH & MONEY MARKET",
               "CASH AND MONEY MARKET", "MONEY MARKET", "CORE", "FCASH", "CORE POSITION", "CASH BALANCE",
               "SWEEP", "USD", "CASH SWEEP", "BANK SWEEP"}
MONEY_MARKET = {"SPAXX", "FDRXX", "FZFXX", "SPRXX", "FZDXX", "FTEXX", "SWVXX", "SNVXX", "SNSXX", "SNOXX", "SWTXX",
                "VMFXX", "VMRXX", "VUSXX", "TTTXX", "QACDS", "MMDA1", "MMDA12"}

UNIT_WORDS = {"shares": "shares", "share": "shares", "sh": "shares", "shs": "shares", "units": "shares",
              "unit": "shares",
              "usd": "usd", "dollars": "usd", "dollar": "usd"}


@dataclass
class Holding:
    ticker: str
    amount: float
    unit: str                       # "shares", "usd" or "weight" (percent, 0 to 100)
    lines: list[int] = field(default_factory=list)
    note: str = ""


@dataclass
class Problem:
    line: int                       # 1-based line in the input, 0 when it is about the whole input
    text: str                       # what was on that line (shortened)
    message: str                    # what went wrong, written for the user
    skipped: bool = False           # True for lines that are expected noise (totals, blank symbols)


@dataclass
class Parsed:
    kind: str                       # "table" or "list"
    holdings: list[Holding]
    problems: list[Problem]
    columns: dict[str, str] = field(default_factory=dict)    # which header was used for what
    weight_total: float | None = None


# ------------------------------------------------------------------ small helpers


def _norm_header(h: str) -> str:
    h = re.sub(r"\(.*?\)|\[.*?\]", " ", (h or "").lower())
    h = h.replace("%", " % ")
    h = re.sub(r"[^a-z0-9%]+", " ", h)
    return " ".join(h.split())


def number(raw: str) -> tuple[float | None, str]:
    """('$1,234.50' -> (1234.5, 'usd'), '12.5%' -> (12.5, 'weight'), '10' -> (10, '')).
    Returns (None, '') for blanks such as '', '--' or 'n/a'."""
    s = (raw or "").strip().replace("\u2212", "-")
    if s.lower() in {"", "-", "--", "n/a", "na", "none", "null"}:
        return None, ""
    hint = "usd" if "$" in s else ("weight" if "%" in s else "")
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("$", "").replace(",", "").replace("%", "").replace(" ", "").replace("+", "")
    if s.upper().endswith("USD"):
        s, hint = s[:-3], "usd"
    try:
        x = float(s)
    except ValueError:
        raise UserError(f"'{raw.strip()[:30]}' is not a number.") from None
    if x != x or abs(x) == float("inf"):
        raise UserError(f"'{raw.strip()[:30]}' is not a number.")
    return (-x if negative else x), hint


def _ticker(raw: str) -> tuple[str | None, str]:
    """Returns (ticker, note). ticker is None for lines that are not holdings
    (totals), and raises UserError for text that cannot be a ticker."""
    text = " ".join((raw or "").split())
    upper = text.upper().rstrip("*").strip()
    if not upper or upper in TOTAL_LABELS or upper.startswith(("TOTAL ", "ACCOUNT TOTAL")):
        return None, ""
    if upper in CASH_LABELS or upper.startswith("CASH ") or upper in MONEY_MARKET or text.endswith("**"):
        note = "" if upper == CASH else f"{text.rstrip('*').strip()} counted as cash"
        return CASH, note
    if " " in upper or re.search(r"\d{6}[CP]\d", upper):
        raise UserError("Looks like an option, bond or other non-stock line. Only stocks, ETFs and cash can be imported.")
    try:
        return clean_ticker(upper), ""
    except UserError:
        raise UserError("This is not a ticker symbol.") from None


def _decode_lines(text: str) -> list[str]:
    text = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if len(lines) > MAX_LINES:
        raise UserError(f"That is more than {MAX_LINES:,} lines. A positions export should be much shorter.")
    return lines


def _delimiter(lines: list[str]) -> str:
    sample = "\n".join(lines[:50])
    for d in ("\t", ",", ";", "|"):
        if d in sample:
            return d
    return ","


def _short(s: str) -> str:
    s = " ".join(s.split())
    return s if len(s) <= 80 else s[:77] + "..."


# ------------------------------------------------------------------ tables with a header


TRANSACTION_HEADERS = {"trade date", "settlement date", "transaction type", "transaction", "activity", "action",
                       "run date", "date"}


def _header_columns(row: list[str]) -> dict | None:
    """Column positions if this row is a header with a symbol column and at least one amount column."""
    cols = {}
    for j, n in enumerate(_norm_header(c) for c in row):
        if n in TICKER_HEADERS and "ticker" not in cols:
            cols["ticker"] = j
        elif n in SHARE_HEADERS and "shares" not in cols:
            cols["shares"] = j
        elif n in VALUE_HEADERS and "usd" not in cols:
            cols["usd"] = j
        elif (n in WEIGHT_HEADERS or (n.startswith("%") and "change" not in n and "gain" not in n)) \
                and "weight" not in cols:
            cols["weight"] = j
    return cols if "ticker" in cols and len(cols) >= 2 else None


def _is_transactions(row: list[str]) -> bool:
    return any(_norm_header(c) in TRANSACTION_HEADERS for c in row)


def _find_header(rows: list[list[str]]):
    for i, row in enumerate(rows[:40]):
        cols = _header_columns(row)
        if cols and not _is_transactions(row):
            return i, cols, row
    return None


def _parse_table(rows, start, cols, header, problems, line_of) -> tuple[list[Holding], dict]:
    out = []
    used = {k: header[j].strip() for k, j in cols.items()}
    for i in range(start + 1, len(rows)):
        row = rows[i]
        line = line_of[i]
        if sum(bool(c.strip()) for c in row) <= 1:
            continue                      # blank lines, titles ("Positions for account ..."), disclaimers
        again = _header_columns(row)
        if again:
            if _is_transactions(row):
                break                     # a list of trades follows the positions (Vanguard): not holdings
            cols = again                  # another account's section with its own header row (Schwab)
            continue
        cell = lambda k: row[cols[k]] if k in cols and cols[k] < len(row) else ""   # noqa: E731
        raw_t = cell("ticker")
        if not raw_t.strip():
            continue                      # footers, disclaimers, sub-headings
        try:
            ticker, note = _ticker(raw_t)
        except UserError as e:
            problems.append(Problem(line, _short(",".join(row)), str(e)))
            continue
        if ticker is None:
            problems.append(Problem(line, _short(",".join(row)), "Total line, skipped.", skipped=True))
            continue
        try:
            vals = {k: number(cell(k))[0] for k in ("shares", "usd", "weight") if k in cols}
        except UserError as e:
            problems.append(Problem(line, _short(",".join(row)), str(e)))
            continue
        if ticker == CASH:
            # Cash lines usually have only a value. For a money market fund, 1 share is about $1.
            amount = vals.get("usd") if vals.get("usd") is not None else vals.get("shares")
            unit = "usd" if amount is not None else ("weight" if vals.get("weight") is not None else None)
            amount = amount if amount is not None else vals.get("weight")
        else:
            unit = next((k for k in ("shares", "usd", "weight") if vals.get(k) is not None), None)
            amount = vals.get(unit) if unit else None
        if unit is None:
            problems.append(Problem(line, _short(",".join(row)), "No amount on this line."))
            continue
        out.append(Holding(ticker, amount, unit, [line], note))
    return out, used


# ------------------------------------------------------------------ plain lists

_LIST_LINE = re.compile(r"^\s*\$?([A-Za-z][A-Za-z0-9.\-/]{0,11}\**)\s*[,;:\t=|]?\s*(.*?)\s*$")
# The amount first: "25 AAPL", "$1,500 MSFT", "10 shares of AAPL", "40% SPY".
_AMOUNT_FIRST = re.compile(r"^\s*(\(?[$]?\s*[\d][\d,]*(?:\.\d+)?\s*%?\)?|\$?\s*\.\d+)\s*"
                           r"(?:(shares?|shs|sh|units|usd|dollars?)\s+)?(?:of\s+)?[,;:\t=|]?\s*"
                           r"\$?([A-Za-z][A-Za-z0-9.\-/]{0,11}\**)\s*$", re.IGNORECASE)


def _parse_list(lines: list[str], plain_unit: str, problems) -> list[Holding]:
    out = []
    for n, raw in enumerate(lines, start=1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not re.search(r"\d", raw) and not re.fullmatch(r"\s*\$?[A-Za-z][A-Za-z.\-/]{0,5}\s*", raw):
            # No number at all: a heading such as "IRA account". Shown as skipped, not as an error.
            problems.append(Problem(n, _short(raw), "No number on this line, read as a heading and skipped.",
                                    skipped=True))
            continue
        first = _AMOUNT_FIRST.match(raw)
        if first:
            word = (first.group(2) or "").lower()
            raw = f"{first.group(3)} {first.group(1)}" + (f" {word}" if word else "")
        m = _LIST_LINE.match(raw)
        if not m:
            problems.append(Problem(n, _short(raw), "Write one holding per line: a ticker, then an amount, "
                                                    "for example AAPL 10."))
            continue
        raw_t, rest = m.group(1), m.group(2)
        unit_word = ""
        words = rest.split()
        if words and words[-1].lower() in UNIT_WORDS:
            unit_word = UNIT_WORDS[words[-1].lower()]
            rest = " ".join(words[:-1])
        if not rest:
            problems.append(Problem(n, _short(raw), "No amount on this line."))
            continue
        if re.search(r"\d[\s,;\t]+[$\d]", rest) and not re.fullmatch(r"\$?\s*\d{1,3}(,\d{3})+(\.\d+)?\s*%?", rest):
            problems.append(Problem(n, _short(raw), "More than one number on this line. Put one amount per line, "
                                                    "or paste the whole table with its header row."))
            continue
        try:
            ticker, note = _ticker(raw_t)
        except UserError as e:
            problems.append(Problem(n, _short(raw), str(e)))
            continue
        try:
            amount, hint = number(rest)
        except UserError:
            problems.append(Problem(n, _short(raw), "Could not read the amount. Write a ticker, then one number, "
                                                    "for example AAPL 10, or paste the whole table with its "
                                                    "header row so the columns can be recognised."))
            continue
        if ticker is None or amount is None:
            problems.append(Problem(n, _short(raw), "Total line, skipped." if ticker is None else
                                    "No amount on this line.", skipped=ticker is None))
            continue
        unit = hint or unit_word or plain_unit
        if ticker == CASH and unit == "shares":
            unit = "usd"
        out.append(Holding(ticker, amount, unit, [n], note))
    return out


# ------------------------------------------------------------------ putting it together


def _combine(holdings: list[Holding], problems: list[Problem]) -> list[Holding]:
    """Same ticker on several lines (for example in two accounts) is added up."""
    merged: dict[str, Holding] = {}
    for h in holdings:
        have = merged.get(h.ticker)
        if have is None:
            merged[h.ticker] = h
        elif have.unit == h.unit:
            have.amount += h.amount
            have.lines += h.lines
        else:
            problems.append(Problem(h.lines[0], h.ticker, f"{h.ticker} is listed twice, once in "
                                    f"{_unit_words(have.unit)} and once in {_unit_words(h.unit)}. "
                                    "Only the first line was kept."))
    for h in merged.values():
        if len(h.lines) > 1:
            h.note = "; ".join(x for x in (h.note, f"added up from {len(h.lines)} lines") if x)
    return list(merged.values())


def _unit_words(unit: str) -> str:
    return {"shares": "shares", "usd": "dollars", "weight": "percent"}[unit]


def parse(text: str, plain_unit: str = "shares", weight_total: float | None = None) -> Parsed:
    """Read holdings from pasted text or the text of an uploaded file."""
    if plain_unit not in ("shares", "usd"):
        raise UserError("Choose shares or dollars for plain numbers.")
    if len(text or "") > MAX_BYTES:
        raise UserError(f"That is too long. The limit is {MAX_BYTES // 1024} KB, far more than a positions export needs.")
    lines = _decode_lines(text)
    if not any(x.strip() for x in lines):
        raise UserError("There was nothing to import. Choose a file or paste your holdings.")
    problems: list[Problem] = []

    delim = _delimiter(lines)
    rows, line_of = [], []
    for n, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            rows.append(next(csv.reader([line], delimiter=delim)))
        except (csv.Error, StopIteration):
            rows.append([line])
        line_of.append(n)
    header = _find_header(rows)
    if header:
        start, cols, header_row = header
        holdings, used = _parse_table(rows, start, cols, header_row, problems, line_of)
        kind = "table"
    else:
        holdings, used, kind = _parse_list(lines, plain_unit, problems), {}, "list"

    bad = [h for h in holdings if h.amount < 0]
    for h in bad:
        problems.append(Problem(h.lines[0], h.ticker, f"{h.ticker} has a negative amount. Short positions and "
                                "negative balances cannot be imported."))
    zero = [h for h in holdings if h.amount == 0]
    for h in zero:
        problems.append(Problem(h.lines[0], h.ticker, f"{h.ticker} has an amount of zero, skipped.", skipped=True))
    holdings = [h for h in holdings if h.amount > 0]

    # Percent weights: turn into dollars over a total, since only the proportions matter for risk.
    weights = [h for h in holdings if h.unit == "weight"]
    total_used = None
    if weights:
        if len(weights) != len(holdings):
            for h in weights:
                problems.append(Problem(h.lines[0], h.ticker, f"{h.ticker} only has a percentage, while other lines "
                                        "have shares or dollars, so it cannot be combined with them. Give its "
                                        "shares or value instead."))
            holdings = [h for h in holdings if h.unit != "weight"]
        else:
            if all(h.amount <= 1 for h in weights) and 0.9 <= sum(h.amount for h in weights) <= 1.1:
                for h in weights:           # written as fractions (0.25) rather than percent (25)
                    h.amount *= 100
            total_used = weight_total or DEFAULT_WEIGHT_TOTAL
            for h in weights:
                h.note = "; ".join(x for x in (h.note, f"{h.amount:g}% of {total_used:,.0f} dollars") if x)
                h.amount = round(total_used * h.amount / 100, 2)
                h.unit = "usd"

    holdings = _combine(holdings, problems)
    holdings.sort(key=lambda h: (h.ticker == CASH, h.ticker))
    problems.sort(key=lambda p: p.line)
    return Parsed(kind=kind, holdings=holdings, problems=problems, columns=used, weight_total=total_used)


def decode_upload(data: bytes) -> str:
    """Bytes of an uploaded file to text, refusing files that are clearly not text."""
    if data[:2] == b"PK" or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise UserError("That looks like an Excel file. In Excel or Google Sheets, use File, Save as (or "
                        "Download) and choose CSV, then upload the CSV file.")
    if data[:5] == b"%PDF-":
        raise UserError("That is a PDF. Download your positions as a CSV file instead, or copy the table "
                        "and paste it in the box.")
    if b"\x00" in data[:4096]:
        raise UserError("That file is not plain text. Upload a .csv or .txt file.")
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


# ------------------------------------------------------------------ carrying the preview to the confirm step


def encode_rows(holdings) -> str:
    """Compact text for a hidden form field: 'AAPL|10|shares;CASH|500|usd'. The confirm
    step checks every row again, so a changed field can do no more than the forms can."""
    return ";".join(f"{h.ticker}|{h.amount!r}|{h.unit}" for h in holdings)


def decode_rows(raw: str) -> list[tuple[str, str, str]]:
    out = []
    for part in (raw or "").split(";"):
        bits = part.split("|")
        if len(bits) != 3:
            raise UserError("The import could not be read. Start again.")
        out.append((bits[0], bits[1], bits[2]))
    return out


# ------------------------------------------------------------------ checking against coverage and limits, saving

MODES = ("add", "replace")


def plan(con, portfolio, parsed: Parsed, mode: str) -> dict:
    """What confirming would do: which lines are covered, which are not, and whether
    the portfolio stays within the holdings limit. Writes nothing."""
    if mode not in MODES:
        raise UserError("Choose whether to add to the portfolio or replace it.")
    dates = service.run_dates()
    fc = service.forecasts_for(dates[-1]) if dates else {}
    model = riskmodel.load()
    covered = service.covered_tickers(model, fc)
    rows, ok = [], []
    for h in parsed.holdings:
        is_ok = h.ticker == CASH or h.ticker in covered
        price = model.close.get(h.ticker) if model is not None and h.unit == "shares" else None
        value = h.amount if h.unit == "usd" else (h.amount * price if price else None)
        rows.append(dict(ticker=h.ticker, amount=h.amount, unit=h.unit, note=h.note, lines=h.lines, ok=is_ok,
                         value=value if is_ok else None,
                         name="Cash" if h.ticker == CASH else (model.names.get(h.ticker, "") if model else "")))
        if is_ok:
            ok.append(h)
    uncovered = [r["ticker"] for r in rows if not r["ok"]]
    existing = {r.ticker for r in service.get_holdings(con, portfolio.id)}
    new = {h.ticker for h in ok}
    final = new if mode == "replace" else existing | new
    limit = settings.LIMITS.max_holdings
    errors = []
    if not ok:
        errors.append("None of the lines can be imported." + (" Forecast data is not available right now, so no "
                      "ticker can be checked. Please try again later." if not fc or model is None else ""))
    if len(final) > limit:
        errors.append(f"This would give the portfolio {len(final)} holdings. A portfolio can have up to {limit}. "
                      + ("Remove some lines and try again." if mode == "replace" else
                         "Remove some lines, or choose to replace the current holdings instead."))
    return dict(rows=rows, uncovered=uncovered, problems=[p for p in parsed.problems if not p.skipped],
                skipped=[p for p in parsed.problems if p.skipped], mode=mode, kind=parsed.kind,
                columns=parsed.columns, weight_total=parsed.weight_total, n_ok=len(ok), final_count=len(final),
                updated=sorted(existing & new), removed=sorted(existing - new) if mode == "replace" else [],
                errors=errors, can_confirm=not errors, encoded=encode_rows(ok))


def apply(con, user, portfolio, encoded: str, mode: str) -> int:
    """Save the confirmed rows. Every row is checked again (ticker, amount, coverage,
    limit). All or nothing: if any row fails, no change is kept."""
    if mode not in MODES:
        raise UserError("Choose whether to add to the portfolio or replace it.")
    rows = decode_rows(encoded)
    if not rows or len(rows) > settings.LIMITS.max_holdings:
        raise UserError(f"A portfolio can have up to {settings.LIMITS.max_holdings} holdings.")
    keep = {clean_ticker(t) for t, _, _ in rows}
    h = store.holdings
    with con.begin_nested():
        if mode == "replace":
            con.execute(sa.delete(h).where(h.c.portfolio_id == portfolio.id, h.c.ticker.notin_(keep)))
        for t, a, u in rows:
            service.set_holding(con, user, portfolio, t, a, u)
    return len(rows)
