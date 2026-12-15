"""Tests for the web app: portfolio risk maths, accounts and security, plan limits,
notices and wording.

The promises being tested:
- portfolio risk uses correlation (it is not a weighted average) and never looks ahead;
- passwords and session tokens are never stored in readable form;
- forms are refused without a valid CSRF token, and sign-in is rate limited;
- one user can never see or change another user's portfolio;
- Free and Pro limits are enforced on the server, with the same numbers for both;
- no page tells anyone what to do with their money.
"""
import re
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from tremor import config, ledger
from tremor.webapp import explain, risk, riskmodel, security, service, settings, store

TICKERS = ["SPY", "AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH", "III", "JJJ", "KKK"]
WEEK1 = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
PASSWORD = "correct horse battery"


# ------------------------------------------------------------------ fixtures


def add_run(path, as_of, sigma=0.02):
    rows = pd.DataFrame([dict(as_of=as_of, ticker=t, horizon=h, model="blend",
                              sigma=sigma * (1 + 0.1 * i) * (2 if h == 21 else 1), mult90=1.6)
                         for i, t in enumerate(TICKERS) for h in (5, 21)])
    now = datetime.fromisoformat(as_of).replace(hour=23, tzinfo=timezone.utc)
    with ledger.connect(path) as con:
        ledger.append_run(con, rows, method_version="1", data_source="test", code_version="test", now=now)


def fake_prices(n=320, seed=1, end="2026-12-14"):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=end, periods=n)
    common = rng.standard_normal(n) * 0.01
    rets = {t: 0.6 * common + rng.standard_normal(n) * 0.01 for t in TICKERS}
    close = pd.DataFrame({t: 100 * np.exp(np.cumsum(r)) for t, r in rets.items()}, index=dates)
    meta = pd.DataFrame({"kind": ["etf"] + ["stock"] * (len(TICKERS) - 1), "name": [f"{t} Corp" for t in TICKERS],
                         "sector": "Test"}, index=TICKERS)
    return close, meta


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A ledger with one week of runs, a correlation model and an empty app database."""
    lpath = tmp_path / "ledger.sqlite"
    for d in WEEK1:
        add_run(lpath, d)
    monkeypatch.setattr(config, "LEDGER_PATH", lpath)
    monkeypatch.setattr(config, "SITE_DIR", tmp_path / "site")
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(tmp_path / "riskmodel.npz"))
    monkeypatch.setenv("TREMOR_APP_DB_URL", f"sqlite:///{tmp_path / 'app.sqlite'}")
    monkeypatch.setattr(settings, "SIGNUP_MODE", "open")
    close, meta = fake_prices()
    riskmodel.save(riskmodel.build_from_frames(close, meta))
    return lpath


@pytest.fixture
def client(world):
    from tremor.webapp.server import create_app
    return TestClient(create_app(), base_url="https://testserver", follow_redirects=False)


def token(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def post(c, url, page=None, **data):
    """Post a form the way a browser would: with the CSRF token from a page."""
    html = c.get(page or url, follow_redirects=True).text
    return c.post(url, data={"csrf": token(html), **data})


def signup(c, email="a@example.com", password=PASSWORD):
    r = post(c, "/account/signup/", email=email, password=password, understood="yes")
    assert r.status_code == 303, r.text
    return r


def make_portfolio(c, name="Main", holdings=(("SPY", "10", "shares"), ("AAA", "2000", "usd"), ("BBB", "5", "shares"))):
    r = post(c, "/app/portfolios/", page="/app/", name=name)
    assert r.status_code == 303, r.text
    url = r.headers["location"].split("?")[0]
    for t, a, u in holdings:
        assert post(c, url, action="set-holding", ticker=t, amount=a, unit=u).status_code == 303
    return url


def set_plan(email, plan):
    with store.engine().begin() as con:
        con.execute(sa.update(store.users).where(store.users.c.email == email).values(plan=plan))


# ------------------------------------------------------------------ risk maths


def test_perfectly_correlated_holdings_give_the_weighted_average():
    r = risk.portfolio_risk([0.5, 0.5], [0.02, 0.04], np.ones((2, 2)))
    assert r.sigma == pytest.approx(0.03)
    assert r.diversification == pytest.approx(0)


def test_less_correlation_means_less_risk_and_contributions_sum_to_one():
    w, s = [0.4, 0.3, 0.3], [0.03, 0.05, 0.02]
    sig = []
    for rho in (1.0, 0.5, 0.0):
        c = np.full((3, 3), rho)
        np.fill_diagonal(c, 1)
        r = risk.portfolio_risk(w, s, c)
        sig.append(r.sigma)
        assert r.contributions.sum() == pytest.approx(1)
    assert sig[0] > sig[1] > sig[2]
    assert sig[2] == pytest.approx(np.sqrt(sum((a * b) ** 2 for a, b in zip(w, s))))
    assert sig[1] == pytest.approx(np.sqrt(np.array(w) * s @ c_half() @ (np.array(w) * s)))


def c_half():
    c = np.full((3, 3), 0.5)
    np.fill_diagonal(c, 1)
    return c


def test_bad_inputs_are_refused():
    with pytest.raises(ValueError):
        risk.portfolio_risk([0.5, 0.6], [0.02, 0.04], np.eye(2))       # weights do not sum to 1
    with pytest.raises(ValueError):
        risk.portfolio_risk([1.5, -0.5], [0.02, 0.04], np.eye(2))      # short position


def test_score_is_fixed_and_rises_with_volatility():
    scores = [risk.score(s, 5) for s in (0.001, 0.01, 0.02, 0.05, 0.2)]
    assert scores == sorted(scores) and scores[0] == 0 and scores[-1] == 100
    assert 40 <= risk.score(0.15 / np.sqrt(252 / 5), 5) <= 50           # a 15%-a-year index sits mid-scale
    assert risk.level(0.15 / np.sqrt(252 / 5), 5) == "Moderate"


def test_correlation_matrix_is_repaired_to_be_valid():
    bad = np.array([[1, 0.9, -0.9], [0.9, 1, 0.9], [-0.9, 0.9, 1.0]])   # impossible combination
    assert np.linalg.eigvalsh(bad).min() < 0
    c, _ = riskmodel.shrink_and_repair(bad, shrink=0.0)
    assert np.linalg.eigvalsh(c).min() > -1e-10
    assert np.allclose(np.diag(c), 1) and np.allclose(c, c.T)


def test_shrinkage_pulls_correlations_towards_the_average():
    raw = np.array([[1, 0.8, 0.0], [0.8, 1, 0.1], [0.0, 0.1, 1.0]])
    c, avg = riskmodel.shrink_and_repair(raw, shrink=0.5)
    assert avg == pytest.approx(0.3)
    assert c[0, 1] == pytest.approx(0.55) and c[0, 2] == pytest.approx(0.15)


def test_correlation_model_never_uses_prices_after_the_as_of_date():
    close, meta = fake_prices()
    cut = close.index[-30]
    a = riskmodel.build_from_frames(close, meta, as_of=cut)
    tampered = close.copy()
    tampered.iloc[-29:] *= np.random.default_rng(9).uniform(0.5, 2, tampered.iloc[-29:].shape)
    b = riskmodel.build_from_frames(tampered, meta, as_of=cut)
    assert a.as_of == b.as_of == str(cut.date())
    assert np.array_equal(a.corr, b.corr) and a.close == b.close


def test_correlation_model_round_trips_and_recovers_structure(world):
    m = riskmodel.load()
    assert set(m.tickers) == set(TICKERS)
    off = m.corr[~np.eye(len(m.tickers), dtype=bool)]
    assert 0.1 < off.mean() < 0.4                                       # true value is about 0.26
    assert np.array_equal(m.sub(["CASH", "SPY"]), [[1, 0], [0, 1]])


class Row:
    def __init__(self, ticker, amount, unit):
        self.ticker, self.amount, self.unit = ticker, amount, unit


def test_portfolio_figure_sits_between_unrelated_and_lockstep(world):
    m = riskmodel.load()
    fc = service.forecasts_for(WEEK1[-1])
    rows = [Row("SPY", 10, "shares"), Row("AAA", 2000, "usd"), Row("BBB", 5, "shares"), Row("CASH", 500, "usd"),
            Row("NOPE", 100, "usd")]
    r = service.compute(rows, WEEK1[-1], fc, m)
    w = r["h"]["5"]
    assert w["unrelated"] < w["sigma"] < w["together"]
    assert r["uncovered"] == ["NOPE"] and 0 < r["coverage"] < 1
    assert sum(h["weight"] for h in r["holdings"]) == pytest.approx(1)
    assert sum(h["c5"] for h in r["holdings"]) == pytest.approx(1)
    assert r["value"] == pytest.approx(10 * m.close["SPY"] + 2000 + 5 * m.close["BBB"] + 500)
    # more cash, same other holdings: a smaller estimated swing
    r2 = service.compute(rows[:3] + [Row("CASH", 50000, "usd")], WEEK1[-1], fc, m)
    assert r2["h"]["5"]["sigma"] < w["sigma"]


def test_weekly_anchor():
    assert service.weekly_anchor([]) is None
    assert service.weekly_anchor(["2026-12-14"]) == "2026-12-14"                    # nothing earlier yet
    assert service.weekly_anchor(WEEK1[:3]) == "2026-12-09"                         # first week not complete
    assert service.weekly_anchor(WEEK1) == "2026-12-11"                             # Friday completes the week
    assert service.weekly_anchor(WEEK1 + ["2026-12-14", "2026-12-15"]) == "2026-12-11"
    assert service.weekly_anchor(WEEK1[:4] + ["2026-12-14"]) == "2026-12-10"        # Friday was a holiday


# ------------------------------------------------------------------ security


def test_passwords_are_hashed_and_checked():
    h = security.hash_password(PASSWORD)
    assert PASSWORD not in h and h.startswith("$argon2id$")
    assert security.verify_password(h, PASSWORD)
    assert not security.verify_password(h, PASSWORD + "x")
    assert not security.verify_password(None, PASSWORD)                 # unknown account
    assert security.password_problem("short") and security.password_problem("a" * 12)
    assert security.password_problem("someone@example.com", "someone@example.com")
    assert security.password_problem(PASSWORD) is None


def test_origin_check():
    assert security.origin_ok(None, "site.test")
    assert security.origin_ok("https://site.test", "site.test")
    assert not security.origin_ok("https://evil.test", "site.test")
    assert not security.origin_ok("null", "site.test")


def test_session_tokens_are_stored_hashed_and_expire(world):
    with store.engine().begin() as con:
        uid = con.execute(sa.insert(store.users).values(email="s@example.com", password_hash="x", plan="free",
                                                        created_at="2026-01-01T00:00:00Z")).inserted_primary_key[0]
        now = store.now()
        tok = security.create_session(con, uid, now)
        stored = con.execute(sa.select(store.sessions)).first()
        assert tok not in (stored.token_hash, stored.csrf_token)
        assert security.load_session(con, tok, now)[1].id == uid
        assert security.load_session(con, "wrong", now) == (None, None)
        later = now + timedelta(days=settings.SESSION_IDLE_DAYS + 1)
        assert security.load_session(con, tok, later) == (None, None)
        assert con.execute(sa.select(sa.func.count()).select_from(store.sessions)).scalar_one() == 0


def test_signup_stores_no_plain_password_and_sets_safe_cookies(client):
    r = signup(client)
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith("__Host-session="))
    assert "HttpOnly" in cookie and "Secure" in cookie and "samesite=lax" in cookie.lower()
    with store.engine().begin() as con:
        u = con.execute(sa.select(store.users)).first()
    assert u.email == "a@example.com" and u.plan == "free" and PASSWORD not in u.password_hash
    assert client.get("/app/").status_code == 200


def test_forms_are_refused_without_a_valid_csrf_token(client):
    assert client.post("/account/signup/", data=dict(email="x@example.com", password=PASSWORD,
                                                     understood="yes")).status_code == 403
    client.get("/account/signup/")
    assert client.post("/account/signup/", data=dict(csrf="guess", email="x@example.com", password=PASSWORD,
                                                     understood="yes")).status_code == 403
    signup(client)
    assert client.post("/app/portfolios/", data=dict(name="X")).status_code == 403
    html = client.get("/app/").text
    r = client.post("/app/portfolios/", data=dict(csrf=token(html), name="X"), headers={"Origin": "https://evil.test"})
    assert r.status_code == 403
    with store.engine().begin() as con:
        assert con.execute(sa.select(sa.func.count()).select_from(store.portfolios)).scalar_one() == 0


def test_signups_are_rate_limited_per_address(client, monkeypatch):
    monkeypatch.setattr(settings, "SIGNUPS_PER_IP", (3, 3600))
    codes = [post(client, "/account/signup/", email="bad", password=PASSWORD, understood="yes").status_code
             for _ in range(4)]
    assert codes == [400, 400, 400, 429]


def test_signup_rules(client, monkeypatch):
    monkeypatch.setattr(settings, "SIGNUPS_PER_IP", (100, 3600))
    assert post(client, "/account/signup/", email="bad", password=PASSWORD, understood="yes").status_code == 400
    assert post(client, "/account/signup/", email="a@example.com", password="short", understood="yes").status_code == 400
    assert post(client, "/account/signup/", email="a@example.com", password=PASSWORD).status_code == 400   # box not ticked
    monkeypatch.setattr(settings, "SIGNUP_MODE", "invite")
    monkeypatch.setattr(settings, "INVITE_CODE", "")
    r = post(client, "/account/signup/", page="/account/login/", email="a@example.com", password=PASSWORD, understood="yes")
    assert r.status_code == 403 and "not opened to new accounts" in r.text    # invite mode with no code = closed
    monkeypatch.setattr(settings, "INVITE_CODE", "family-2026")
    assert post(client, "/account/signup/", email="a@example.com", password=PASSWORD, understood="yes",
                invite="wrong").status_code == 400
    assert post(client, "/account/signup/", email="a@example.com", password=PASSWORD, understood="yes",
                invite="family-2026").status_code == 303
    other = TestClient(client.app, base_url="https://testserver", follow_redirects=False)
    r = post(other, "/account/signup/", email="A@example.com", password=PASSWORD, understood="yes", invite="family-2026")
    assert r.status_code == 400 and "already exists" in r.text          # one account per email, any letter case


def test_login_logout_and_rate_limit(client):
    signup(client)
    assert post(client, "/account/logout/", page="/app/").status_code == 303
    assert client.get("/app/").status_code == 303                       # signed out: sent to sign-in
    bad = post(client, "/account/login/", email="a@example.com", password="wrong password")
    unknown = post(client, "/account/login/", email="nobody@example.com", password="wrong password")
    assert bad.status_code == unknown.status_code == 401
    assert "do not match" in bad.text and "do not match" in unknown.text   # same answer: no hint which emails exist
    r = post(client, "/account/login/", email="A@Example.com ", password=PASSWORD, next="//evil.test/")
    assert r.status_code == 303 and r.headers["location"] == "/app/"    # no redirect to other sites
    post(client, "/account/logout/", page="/app/")
    for _ in range(settings.LOGIN_FAILS_PER_EMAIL[0]):
        post(client, "/account/login/", email="a@example.com", password="wrong password")
    blocked = post(client, "/account/login/", email="a@example.com", password=PASSWORD)
    assert blocked.status_code == 429                                   # even the right password must wait


def test_change_password_and_delete_account(client):
    signup(client)
    make_portfolio(client)
    assert post(client, "/account/password/", page="/account/", current="nope", new="another long password").status_code == 400
    assert post(client, "/account/password/", page="/account/", current=PASSWORD, new="another long password").status_code == 303
    assert client.get("/app/").status_code == 200
    assert post(client, "/account/delete/", page="/account/", current="wrong").status_code == 400
    assert post(client, "/account/delete/", page="/account/", current="another long password").status_code == 303
    with store.engine().begin() as con:
        for t in (store.users, store.sessions, store.portfolios, store.holdings, store.snapshots):
            assert con.execute(sa.select(sa.func.count()).select_from(t)).scalar_one() == 0, t.name


def test_security_headers(client):
    r = client.get("/market/")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert "strict-transport-security" in r.headers
    signup(client)
    r = client.get("/app/")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-robots-tag"] == "noindex"
    assert "<script" not in r.text and "style=" not in r.text          # nothing the policy would block


def test_one_user_cannot_reach_anothers_portfolio(world):
    from tremor.webapp.server import create_app
    app = create_app()
    a = TestClient(app, base_url="https://testserver", follow_redirects=False)
    b = TestClient(app, base_url="https://testserver", follow_redirects=False)
    signup(a, "a@example.com")
    url = make_portfolio(a)
    signup(b, "b@example.com")
    set_plan("b@example.com", "pro")
    assert b.get(url).status_code == 404
    assert b.get(url + "history.csv").status_code == 404
    for action in ("delete", "rename", "set-holding", "remove-holding"):
        r = post(b, url, page="/app/", action=action, name="hacked", ticker="SPY", amount="1", unit="usd", holding="1")
        assert r.status_code == 404
    assert "Main" in a.get(url).text
    with store.engine().begin() as con:
        assert con.execute(sa.select(sa.func.count()).select_from(store.holdings)).scalar_one() == 3


# ------------------------------------------------------------------ plans


def test_free_plan_limits_and_gating(client, world):
    signup(client)
    many = [("SPY", "1", "shares")] + [(t, "100", "usd") for t in TICKERS[1:10]]
    url = make_portfolio(client, holdings=many)
    r = post(client, url, action="set-holding", ticker="KKK", amount="5", unit="usd")
    assert r.status_code == 400 and "up to 10 holdings" in r.text       # the 11th is refused
    assert post(client, url, action="set-holding", ticker="SPY", amount="3", unit="shares").status_code == 303   # edits still work
    r = post(client, "/app/portfolios/", page="/app/", name="Second")
    assert r.status_code == 400 and "includes 1 portfolio" in r.text
    r = post(client, url, action="set-holding", ticker="ZZZZ", amount="5", unit="usd")
    assert r.status_code == 400 and "not covered" in r.text
    assert post(client, url, action="set-holding", ticker="SPY", amount="-5", unit="usd").status_code == 400
    assert post(client, url, action="alerts", threshold="10", enabled="yes").status_code == 400   # Pro only
    html = client.get(url).text
    assert "Risk score" in html and "Estimated typical move" in html
    assert "Estimated 90% range for the next week" not in html and "part of the Pro plan" in html
    assert client.get(url + "history.csv").status_code == 404


def test_free_is_weekly_pro_is_daily_with_the_same_numbers(client, world):
    add_run(world, "2026-12-14", sigma=0.021)                          # Monday of a new week
    add_run(world, "2026-12-15", sigma=0.022)
    signup(client)
    url = make_portfolio(client)
    free = client.get(url).text
    assert "close of Dec 11, 2026" in free                             # last run of the completed week
    with store.engine().begin() as con:
        free_snap = con.execute(sa.select(store.snapshots)).first()
    set_plan("a@example.com", "pro")
    pro = client.get(url).text
    assert "close of Dec 15, 2026" in pro and "Estimated 90% range for the next week" in pro
    assert client.get(url + "history.csv").status_code == 200
    # Same method for everyone: recomputing the free date by hand gives the stored free figure.
    with store.engine().begin() as con:
        rows = service.get_holdings(con, free_snap.portfolio_id)
    again = service.compute(rows, "2026-12-11", service.forecasts_for("2026-12-11"), riskmodel.load())
    assert again["h"]["5"]["sigma"] == pytest.approx(free_snap.sigma5)


def test_pro_notice_when_the_estimate_jumps_but_not_when_holdings_change(client, world):
    signup(client)
    set_plan("a@example.com", "pro")
    url = make_portfolio(client)
    client.get(url)                                                     # saves the Dec 11 estimate
    post(client, url, action="set-holding", ticker="CCC", amount="9000", unit="usd")   # an edit: a big change in risk
    add_run(world, "2026-12-14", sigma=0.0205)
    client.get(url)
    with store.engine().begin() as con:
        assert con.execute(sa.select(sa.func.count()).select_from(store.alerts)).scalar_one() == 0
    add_run(world, "2026-12-15", sigma=0.03)                            # forecasts jump about 46%
    html = client.get(url).text
    with store.engine().begin() as con:
        a = con.execute(sa.select(store.alerts)).fetchall()
    assert len(a) == 1 and a[0].direction == "up" and a[0].from_as_of == "2026-12-14"
    assert "rose about 46%" in html
    dash = client.get("/app/").text
    assert "Change notice" in dash and "not a suggestion to act" in dash
    assert post(client, f"/app/alerts/{a[0].id}/read/", page="/app/", next="/app/").status_code == 303
    assert "Change notice" not in client.get("/app/").text
    add_run(world, "2026-12-16", sigma=0.031)                           # still high: no repeat notice
    client.get(url)
    with store.engine().begin() as con:
        assert con.execute(sa.select(sa.func.count()).select_from(store.alerts)).scalar_one() == 1


def test_refresh_job_builds_history_without_visits(client, world):
    signup(client)
    set_plan("a@example.com", "pro")
    url = make_portfolio(client)
    client.get(url)
    for d in ("2026-12-14", "2026-12-15"):
        add_run(world, d)
        assert service.refresh_all() == dict(refreshed=1, skipped=0)
    csv_text = client.get(url + "history.csv").text
    assert [line.split(",")[0] for line in csv_text.strip().splitlines()[1:]] == ["2026-12-11", "2026-12-14", "2026-12-15"]
    assert "<polyline" in client.get(url).text


def test_app_survives_missing_forecast_data(client, world, monkeypatch, tmp_path):
    signup(client)
    url = make_portfolio(client)
    monkeypatch.setattr(config, "LEDGER_PATH", tmp_path / "nothing.sqlite")
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(tmp_path / "nothing.npz"))
    for path in (url, "/app/", "/market/"):
        r = client.get(path)
        assert r.status_code == 200
    assert "not available right now" in client.get(url).text


# ------------------------------------------------------------------ wording

BANNED = ("you should", "we recommend", "we suggest", "consider selling", "consider buying", "buy now", "sell now",
          "rebalance", "reduce your", "increase your", "guaranteed", "will rise", "will fall", "safe investment",
          "beat the market")


def test_no_page_gives_advice_and_every_page_has_the_disclaimer(client, world):
    add_run(world, "2026-12-14", sigma=0.03)

    def check(pages):
        for path in pages:
            r = client.get(path)
            assert r.status_code == 200, path
            low = r.text.lower()
            assert "not investment advice" in low, path
            for banned in BANNED:
                assert banned not in low, f"{banned!r} on {path}"

    check(["/market/", "/methodology/portfolio-risk/", "/account/login/", "/account/signup/"])   # signed out
    signup(client)
    set_plan("a@example.com", "pro")
    url = make_portfolio(client)
    client.get(url)
    check(["/market/", "/methodology/portfolio-risk/", "/account/", "/app/", url])
    html = client.get(url).text
    assert "This is not a worst case" in html and "not predictions of direction" in html
    assert "no model can reliably predict the market" in client.get("/methodology/portfolio-risk/").text
    assert config.SITE_NAME in html


def test_product_name_comes_from_one_setting(client, monkeypatch):
    from tremor.webapp import views
    monkeypatch.setattr(config, "SITE_NAME", "Another Name")
    monkeypatch.setattr(views, "_env", None)
    html = client.get("/account/signup/").text
    assert "Another Name" in html and "Squallcast" not in html
    monkeypatch.setattr(views, "_env", None)


def test_explanations_read_sensibly(world):
    m = riskmodel.load()
    fc = service.forecasts_for(WEEK1[-1])
    r = service.compute([Row("SPY", 10, "shares"), Row("AAA", 2000, "usd")], WEEK1[-1], fc, m)
    text = " ".join(explain.headline(r) + explain.diversification(r) + explain.concentration(r) + explain.ranges(r))
    assert "either way" in text and "lockstep" in text and "9 weeks in 10" in text
    one = service.compute([Row("SPY", 10, "shares")], WEEK1[-1], fc, m)
    assert "no diversification effect" in explain.diversification(one)[0]
    assert explain.change_words(0.0205, 0.02) == "little changed"
    assert explain.change_words(0.03, 0.02) == "up about 50%"
