"""Tests for importing holdings from a brokerage CSV export or a pasted list.

The promises being tested:
- common export layouts (header rows in different places, $ and commas, cash
  lines, totals, disclaimers, the same ticker in two accounts) are read correctly;
- anything that cannot be read is reported line by line, never silently guessed;
- nothing is saved until the user confirms, and the confirm step checks every row
  again (coverage, amounts, the holdings limit), all or nothing;
- the uploaded file itself is never stored;
- the import page gives no advice and carries the disclaimer.
"""
import re

import pytest
import sqlalchemy as sa

from tremor.webapp import importer, service, settings, store
from tremor.webapp.service import UserError

from test_webapp import BANNED, client, make_portfolio, post, signup, token, world  # noqa: F401  (fixtures)


def by_ticker(parsed):
    return {h.ticker: (h.amount, h.unit) for h in parsed.holdings}


def messages(parsed):
    return [p.message for p in parsed.problems if not p.skipped]


# ------------------------------------------------------------------ reading files and lists

FIDELITY_LIKE = '''\ufeffAccount Number,Account Name,Symbol,Description,Quantity,Last Price,Current Value,Percent Of Account,Cost Basis Total,Type
X12345678,Individual,AAA,AAA CORP,10,$101.50,$1015.00,40.12%,$900.00,Cash,
X12345678,Individual,SPAXX**,HELD IN MONEY MARKET,,,$512.30,20.25%,,Cash,
X12345678,Individual,Pending Activity,,,,$-20.00,,,,
Z87654321,ROTH IRA,AAA,AAA CORP,5,$101.50,$507.50,30.00%,$480.00,Cash,
Z87654321,ROTH IRA,BRK.B,BERKSHIRE HATHAWAY INC CL B,2,$450.00,$900.00,10.00%,$800.00,Cash,

"The data and information in this spreadsheet is provided to you solely for your use and is not for distribution."
"Date downloaded 12/16/2026 4:05 PM ET"
'''

SCHWAB_LIKE = '''"Positions for account Individual ...123 as of 04:05 PM ET, 2026/12/16"
"Symbol","Description","Qty (Quantity)","Price (Price)","Mkt Val (Market Value)","% of Acct (% of Account)","Security Type"
"BBB","BBB INC","1,200","$10.00","$12,000.00","60.00%","Equity"
"CCC","CCC CO","(5)","$20.00","-$100.00","-0.5%","Equity"
"AAPL 01/16/2027 200.00 C","CALL APPLE INC","1","$5.00","$500.00","2.5%","Option"
"Cash & Cash Investments","--","--","--","$3,000.00","15.00%","Cash and Money Market"
"Account Total","--","--","--","$20,000.00","100%","--"
'''

VANGUARD_LIKE = '''Account Number,Investment Name,Symbol,Shares,Share Price,Total Value
12345678,VANGUARD S&P 500 ETF,SPY,4.5,500.00,2250.00
12345678,VANGUARD FEDERAL MONEY MARKET,VMFXX,1500.25,1.00,1500.25
12345678,VANGUARD 500 INDEX ADMIRAL,VFIAX,10,450.00,4500.00



Trade Date,Settlement Date,Transaction Type,Symbol,Shares
2026-12-01,2026-12-02,Buy,SPY,1
'''


def test_reads_a_fidelity_style_export():
    p = importer.parse(FIDELITY_LIKE)
    assert p.kind == "table"
    assert by_ticker(p) == {"AAA": (15.0, "shares"), "BRK-B": (2.0, "shares"), "CASH": (512.30, "usd")}
    aaa = next(h for h in p.holdings if h.ticker == "AAA")
    assert aaa.lines == [2, 5] and "added up from 2 lines" in aaa.note          # two accounts
    assert "SPAXX counted as cash" in next(h for h in p.holdings if h.ticker == "CASH").note
    assert messages(p) == []                                                  # pending line is skipped, not an error
    assert any(x.skipped for x in p.problems)
    assert p.columns["ticker"] == "Symbol" and p.columns["shares"] == "Quantity"


def test_reads_a_schwab_style_export_and_reports_what_it_cannot_use():
    p = importer.parse(SCHWAB_LIKE)
    assert by_ticker(p) == {"BBB": (1200.0, "shares"), "CASH": (3000.0, "usd")}
    errs = messages(p)
    assert any("CCC has a negative amount" in m for m in errs)               # short position
    assert any("option" in m for m in errs)                                   # option line
    assert not any("Account Total" in m for m in errs)                        # total is skipped quietly
    assert p.columns["shares"] == "Qty (Quantity)" and p.columns["usd"] == "Mkt Val (Market Value)"


def test_reads_a_vanguard_style_export_and_ignores_the_transactions_below():
    p = importer.parse(VANGUARD_LIKE)
    assert by_ticker(p) == {"SPY": (4.5, "shares"), "CASH": (1500.25, "usd"), "VFIAX": (10.0, "shares")}
    assert messages(p) == []                                                  # the trades table is not read


def test_export_with_one_section_per_account():
    text = ('"Positions for account Individual ...123"\n"Symbol","Qty (Quantity)","Mkt Val (Market Value)"\n'
            '"AAA","10","$1,000.00"\n"Account Total","--","$1,000.00"\n\n'
            '"Positions for account Roth ...456"\n"Symbol","Qty (Quantity)","Mkt Val (Market Value)"\n'
            '"AAA","5","$500.00"\n"BBB","1","$10.00"\n')
    p = importer.parse(text)
    assert by_ticker(p) == {"AAA": (15.0, "shares"), "BBB": (1.0, "shares")}
    assert messages(p) == []                                                  # titles and totals skipped quietly


def test_tab_separated_paste_from_a_web_page():
    text = "Symbol\tName\tShares\tValue\nAAA\tAAA Corp\t3\t$300.00\nBBB\tBBB Inc\t7\t$70.00\n"
    assert by_ticker(importer.parse(text)) == {"AAA": (3.0, "shares"), "BBB": (7.0, "shares")}


def test_value_only_and_weight_only_tables():
    p = importer.parse("Ticker,Market value\nAAA,\"1,500.00\"\nBBB,$500\n")
    assert by_ticker(p) == {"AAA": (1500.0, "usd"), "BBB": (500.0, "usd")}
    p = importer.parse("Ticker,Weight\nAAA,60%\nBBB,40%\n", weight_total=50_000)
    assert by_ticker(p) == {"AAA": (30_000.0, "usd"), "BBB": (20_000.0, "usd")}
    assert p.weight_total == 50_000
    p = importer.parse("ticker,weight\nAAA,0.75\nBBB,0.25\n")                 # fractions, default total
    assert by_ticker(p) == {"AAA": (7_500.0, "usd"), "BBB": (2_500.0, "usd")}


def test_plain_list():
    text = "AAPL 10\n msft  $2,500 \n$spy: 3 shares\nbrk/b, 2\nCASH 1000\n# a comment\n\nGGG 1,250.5\n"
    p = importer.parse(text)
    assert p.kind == "list"
    assert by_ticker(p) == {"AAPL": (10.0, "shares"), "MSFT": (2500.0, "usd"), "SPY": (3.0, "shares"),
                            "BRK-B": (2.0, "shares"), "CASH": (1000.0, "usd"), "GGG": (1250.5, "shares")}
    assert by_ticker(importer.parse("AAA 100\nBBB 50", plain_unit="usd")) == {"AAA": (100.0, "usd"),
                                                                               "BBB": (50.0, "usd")}


def test_amount_first_list_with_account_headings():
    text = ("Taxable account\n12 AAA\n7 BBB\nRetirement account\n3 aaa\n$1,500 ccc\n10 shares of DDD\n"
            "40% EEE\n")
    p = importer.parse(text)
    got = by_ticker(p)
    assert got["AAA"] == (15.0, "shares")                                    # added up across accounts
    assert got["BBB"] == (7.0, "shares") and got["CCC"] == (1500.0, "usd") and got["DDD"] == (10.0, "shares")
    assert [x.line for x in p.problems if x.skipped] == [1, 4]               # account names are headings
    assert len(messages(p)) == 1 and "only has a percentage" in messages(p)[0]   # EEE 40% mixed with shares


def test_plain_list_problems_are_reported_by_line():
    p = importer.parse("AAA 10 20\nBBB\nCCC 1.2.3\nDDD -5\nEEE 0\nFFF 10%\nGGG 5\n")
    errs = {x.line: x.message for x in p.problems}
    assert "More than one number" in errs[1]
    assert "No amount" in errs[2]
    assert "Could not read the amount" in errs[3]
    assert "negative" in errs[4]
    assert "zero" in errs[5] and next(x for x in p.problems if x.line == 5).skipped
    assert "only has a percentage" in errs[6]                                # mixed with shares lines
    assert by_ticker(p) == {"GGG": (5.0, "shares")}


def test_same_ticker_in_different_units_keeps_the_first():
    p = importer.parse("AAA 10\nAAA $500\n")
    assert by_ticker(p) == {"AAA": (10.0, "shares")}
    assert "listed twice" in messages(p)[0]


def test_numbers():
    assert importer.number("$1,234.50") == (1234.5, "usd")
    assert importer.number("12.5%") == (12.5, "weight")
    assert importer.number("(1,000)") == (-1000.0, "")
    assert importer.number("--") == (None, "")
    assert importer.number("1500 USD") == (1500.0, "usd")
    for bad in ("abc", "nan", "inf", "1.2.3"):
        with pytest.raises(UserError):
            importer.number(bad)


def test_empty_huge_and_non_text_input_is_refused():
    with pytest.raises(UserError, match="nothing to import"):
        importer.parse("  \n\n")
    with pytest.raises(UserError, match="too long"):
        importer.parse("AAA 1\n" * (importer.MAX_BYTES // 6 + 10))
    with pytest.raises(UserError, match="Excel"):
        importer.decode_upload(b"PK\x03\x04rest-of-a-zip")
    with pytest.raises(UserError, match="PDF"):
        importer.decode_upload(b"%PDF-1.7 ...")
    with pytest.raises(UserError, match="not plain text"):
        importer.decode_upload(b"AAA\x00\x00\x01")
    assert importer.decode_upload("Symbol,Value\nAAA,\u00a31\n".encode("cp1252")).startswith("Symbol")
    assert importer.decode_upload(b"\xef\xbb\xbfSymbol").startswith("Symbol")


def test_rows_round_trip_through_the_hidden_field():
    p = importer.parse("AAA 10\nCASH 99.5\n")
    assert importer.decode_rows(importer.encode_rows(p.holdings)) == [("AAA", "10.0", "shares"),
                                                                       ("CASH", "99.5", "usd")]
    with pytest.raises(UserError):
        importer.decode_rows("AAA|10")


# ------------------------------------------------------------------ the import page

UPLOAD = "Account Number,Symbol,Quantity,Current Value\nACCT-998877,AAA,10,$1000\nACCT-998877,BBB,$5,\n" \
         "ACCT-998877,ZZZZ,3,$30\nACCT-998877,SPAXX**,,$250.00\n"


def import_url(url):
    return url + "import/"


def upload(c, url, content, **fields):
    html = c.get(import_url(url)).text
    return c.post(import_url(url), data={"csrf": token(html), "step": "preview", "mode": "add", **fields},
                  files={"file": ("positions.csv", content.encode(), "text/csv")})


def saved(url):
    pid = int(url.rstrip("/").split("/")[-1])
    with store.engine().begin() as con:
        return {r.ticker: (r.amount, r.unit) for r in service.get_holdings(con, pid)}


def confirm(c, url, preview_html):
    rows = re.search(r'name="rows" value="([^"]*)"', preview_html).group(1).replace("&#34;", '"')
    mode = re.search(r'name="mode" value="([^"]*)"', preview_html).group(1)
    return c.post(import_url(url), data={"csrf": token(preview_html), "step": "confirm", "mode": mode, "rows": rows})


def test_upload_preview_then_confirm(client, world):
    signup(client)
    url = make_portfolio(client, holdings=(("SPY", "1", "shares"),))
    page = client.get(url).text
    assert "/import/" in page
    r = upload(client, url, UPLOAD)
    assert r.status_code == 200, r.text
    html = r.text
    assert "Check before saving" in html
    assert "ZZZZ is not covered" in html and "Not covered, will be left out" in html
    assert "SPAXX counted as cash" in html
    assert "BBB" in html                                                     # "$5" in Quantity: read as 5
    assert saved(url) == {"SPY": (1.0, "shares")}                            # nothing saved yet
    r = confirm(client, url, html)
    assert r.status_code == 303 and r.headers["location"].endswith("?msg=imported")
    assert saved(url) == {"SPY": (1.0, "shares"), "AAA": (10.0, "shares"), "BBB": (5.0, "shares"),
                          "CASH": (250.0, "usd")}
    # The file is not kept anywhere: its account number appears nowhere in the app database.
    with store.engine().begin() as con:
        for table in store.meta.sorted_tables:
            for row in con.execute(sa.select(table)).fetchall():
                assert "998877" not in repr(tuple(row)), table.name
    assert "Import saved" in client.get(url + "?msg=imported").text


def test_paste_and_replace_mode(client, world):
    signup(client)
    url = make_portfolio(client)                                             # SPY, AAA, BBB
    html = post(client, import_url(url), step="preview", mode="replace", text="CCC 4\nDDD $800\nAAA 2",
                plain_unit="shares").text
    assert "will be <strong>replaced</strong>" in html and "BBB, SPY will be removed" in html
    assert confirm(client, url, html).status_code == 303
    assert saved(url) == {"AAA": (2.0, "shares"), "CCC": (4.0, "shares"), "DDD": (800.0, "usd")}


def test_weights_need_no_total(client, world):
    signup(client)
    url = make_portfolio(client, holdings=())
    html = post(client, import_url(url), step="preview", mode="add", text="AAA 60%\nBBB 40%").text
    assert "out of\n$10,000" in html or "$10,000" in html
    confirm(client, url, html)
    assert saved(url) == {"AAA": (6000.0, "usd"), "BBB": (4000.0, "usd")}


def test_limit_is_checked_in_preview_and_again_on_confirm(client, world, monkeypatch):
    monkeypatch.setattr(settings, "LIMITS", settings.Limits(max_portfolios=5, max_holdings=3))
    signup(client)
    url = make_portfolio(client, holdings=(("SPY", "1", "shares"),))
    html = post(client, import_url(url), step="preview", mode="add", text="AAA 1\nBBB 1\nCCC 1").text
    assert "would give the portfolio 4 holdings" in html and "up to 3" in html
    assert 'name="step" value="confirm"' not in html                          # no save button
    # A hand-made confirm is refused too, and nothing is half-saved.
    r = post(client, import_url(url), step="confirm", mode="add",
             rows="AAA|1|shares;BBB|1|shares;CCC|1|shares")
    assert r.status_code == 400 and "up to 3 holdings" in r.text
    assert saved(url) == {"SPY": (1.0, "shares")}
    # Replacing stays within the limit, so it is allowed.
    html = post(client, import_url(url), step="preview", mode="replace", text="AAA 1\nBBB 1\nCCC 1").text
    assert confirm(client, url, html).status_code == 303
    assert set(saved(url)) == {"AAA", "BBB", "CCC"}


def test_confirm_checks_every_row_again(client, world):
    signup(client)
    url = make_portfolio(client, holdings=(("SPY", "1", "shares"),))
    for rows in ("AAA|1|shares;ZZZZ|1|shares", "AAA|-1|shares", "AAA|1|euros", "<script>|1|shares", "", "AAA|1"):
        r = post(client, import_url(url), step="confirm", mode="replace", rows=rows)
        assert r.status_code == 400, rows
    assert post(client, import_url(url), step="confirm", mode="wipe", rows="AAA|1|shares").status_code == 400
    assert saved(url) == {"SPY": (1.0, "shares")}                            # all or nothing


def test_import_errors_are_shown_plainly(client, world):
    signup(client)
    url = make_portfolio(client, holdings=())
    r = upload(client, url, "")
    assert r.status_code == 400 and "nothing to import" in r.text
    html = client.get(import_url(url)).text
    r = client.post(import_url(url), data={"csrf": token(html), "step": "preview", "mode": "add"},
                    files={"file": ("book.xlsx", b"PK\x03\x04zipdata", "application/octet-stream")})
    assert r.status_code == 400 and "Save as" in r.text
    r = client.post(import_url(url), data={"csrf": token(html), "step": "preview", "mode": "add"},
                    files={"file": ("big.csv", b"AAA,1\n" * (importer.MAX_BYTES // 6 + 10), "text/csv")})
    assert r.status_code == 400 and "too large" in r.text
    r = post(client, import_url(url), step="preview", mode="add", text="ZZZZ 5\nYYYY 3")
    assert r.status_code == 200 and "None of the lines can be imported" in r.text
    assert 'name="step" value="confirm"' not in r.text


def test_import_needs_csrf_sign_in_and_ownership(client, world):
    signup(client)
    url = make_portfolio(client, holdings=())
    r = client.post(import_url(url), data={"step": "preview", "mode": "add", "text": "AAA 1"},
                    files={"file": ("p.csv", b"", "text/csv")})
    assert r.status_code == 403
    client.post("/account/logout/", data={"csrf": token(client.get("/app/").text)})
    assert client.get(import_url(url)).status_code == 303                   # sign in first
    signup(client, email="b@example.com")
    assert client.get(import_url(url)).status_code == 404                   # not their portfolio
    r = post(client, import_url(url), step="confirm", mode="add", rows="AAA|1|shares")
    assert r.status_code == 404
    assert saved(url) == {}


def test_import_page_gives_no_advice(client, world):
    signup(client)
    url = make_portfolio(client)
    pages = [client.get(import_url(url)).text,
             post(client, import_url(url), step="preview", mode="replace", text=UPLOAD).text]
    for html in pages:
        low = html.lower()
        assert "not investment advice" in low
        for banned in BANNED:
            assert banned not in low, banned
