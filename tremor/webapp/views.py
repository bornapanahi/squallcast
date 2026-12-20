"""The pages. Each function below handles one URL.

Every request goes through `_run`, which opens one database transaction, works
out who is signed in, and refuses any form post that fails the CSRF checks. The
page functions themselves are plain (non-async) Python, run in a worker thread,
so slow database calls never freeze the server for other visitors.
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import math
from dataclasses import dataclass
from urllib.parse import quote

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from .. import config
from ..site import Page, make_env
from . import explain, importer, risk, riskmodel, security, service, settings, store
from .service import UserError

_env = None

MESSAGES = {
    "created": "Portfolio created. Add your holdings below, one at a time or by importing a list.",
    "saved": "Saved.",
    "removed": "Holding removed.",
    "deleted": "Portfolio deleted.",
    "imported": "Import saved. Your holdings are listed below.",
    "password": "Password changed. Other devices have been signed out.",
    "signed-out": "You are signed out.",
    "account-deleted": "Your account and all its data have been deleted.",
}


def env():
    global _env
    if _env is None:
        _env = make_env()
        _env.filters.update(swing=explain.swing, money=explain.money, datew=explain.date_words,
                            signed=explain.signed, signed_money=explain.signed_money)
    return _env


@dataclass
class Ctx:
    request: Request
    con: sa.Connection
    form: dict
    user: object | None
    session: object | None
    csrf: str
    ip: str
    now: object


def client_ip(request: Request) -> str:
    if settings.TRUST_PROXY:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[-1].strip()      # the entry added by our own proxy
    return request.client.host if request.client else "unknown"


def render(ctx: Ctx, template: str, title: str, status: int = 200, description: str = "", index: bool = False,
           **data) -> HTMLResponse:
    page = Page(ctx.request.url.path, f"{title} | {config.SITE_NAME}", description or f"{title}.", template,
                index=index)
    html = env().get_template(f"webapp/{template}").render(
        page=page, user=ctx.user, limits=settings.LIMITS, csrf=ctx.csrf, message=MESSAGES.get(
            ctx.request.query_params.get("msg", "")), data_source=config.PRICE_SOURCE,
        updated=store.iso(ctx.now), **data)
    return HTMLResponse(html, status_code=status)


def redirect(path: str, msg: str = "") -> RedirectResponse:
    return RedirectResponse(path + (f"?msg={quote(msg)}" if msg else ""), status_code=303)


def _cookie(resp: Response, name: str, value: str, max_age: int | None) -> None:
    resp.set_cookie(name, value, max_age=max_age, path="/", secure=not settings.DEV, httponly=True,
                    samesite="lax")


def _run(fn, request: Request, form: dict, login: bool) -> Response:
    now = store.now()
    with store.engine().begin() as con:
        session, user = security.load_session(con, request.cookies.get(security.SESSION_COOKIE), now)
        anon = request.cookies.get(security.CSRF_COOKIE)
        csrf = session.csrf_token if session else (anon or security.new_csrf_token())
        ctx = Ctx(request, con, form, user, session, csrf, client_ip(request), now)
        if request.method == "POST":
            expected = session.csrf_token if session else anon
            if not (security.origin_ok(request.headers.get("origin"), request.headers.get("host"))
                    and security.csrf_ok(expected, form.get("csrf"))):
                resp = render(ctx, "message.html", "Please try again", 403, heading="Please try again",
                              body="This form expired or was sent from another site. Go back, reload the page "
                                   "and send it again.")
            elif login and user is None:
                resp = redirect("/account/login/")
            else:
                resp = fn(ctx)
        elif login and user is None:
            resp = RedirectResponse("/account/login/?next=" + quote(request.url.path), status_code=303)
        else:
            resp = fn(ctx)
        touched = any(c.startswith(security.CSRF_COOKIE + "=") for c in resp.headers.getlist("set-cookie"))
        if session is None and anon != csrf and not touched:
            _cookie(resp, security.CSRF_COOKIE, csrf, None)
        return resp


def view(fn, login: bool = True, upload: bool = False):
    """upload=True is only for the import page: it accepts one file and longer text,
    both capped at importer.MAX_BYTES. Every other form keeps the small limits."""
    async def endpoint(request: Request) -> Response:
        form = {}
        if request.method == "POST":
            if upload:
                form = await _read_upload_form(request)
            else:
                data = await request.form(max_files=0, max_fields=20)
                form = {k: str(v)[:2000] for k, v in data.items()}
        return await run_in_threadpool(_run, fn, request, form, login)
    return endpoint


async def _read_upload_form(request: Request) -> dict:
    """The file's text goes into form['file_text'] (or a message into form['file_error']).
    The file itself is never saved to disk by us or kept after the request."""
    cap = importer.MAX_BYTES
    if int(request.headers.get("content-length") or 0) > cap + 64 * 1024:
        return {"file_error": f"That is too large. The limit is {cap // 1024} KB."}
    form: dict = {}
    async with request.form(max_files=1, max_fields=20, max_part_size=cap + 1) as data:
        for k, v in data.items():
            if isinstance(v, str):
                form[k] = v[:cap + 1]
            elif k == "file" and v.filename:
                raw = await v.read(cap + 1)
                if len(raw) > cap:
                    form["file_error"] = f"That file is too large. The limit is {cap // 1024} KB."
                else:
                    try:
                        form["file_text"] = importer.decode_upload(raw)
                    except UserError as e:
                        form["file_error"] = str(e)
    return form


def not_found(ctx: Ctx) -> HTMLResponse:
    return render(ctx, "message.html", "Not found", 404, heading="Page not found",
                  body="That page does not exist, or it belongs to a different account.")


# ------------------------------------------------------------------ accounts


def _signup_open() -> bool:
    return settings.SIGNUP_MODE == "open" or (settings.SIGNUP_MODE == "invite" and bool(settings.INVITE_CODE))


def _safe_next(raw: str | None) -> str:
    """Only ever redirect to our own app pages (prevents 'open redirect' phishing links)."""
    return raw if raw and raw.startswith("/app/") and "//" not in raw and "\\" not in raw else "/app/"


def _sign_in(ctx: Ctx, user_id: int, to: str) -> Response:
    token = security.create_session(ctx.con, user_id, ctx.now)
    ctx.con.execute(sa.update(store.users).where(store.users.c.id == user_id)
                    .values(last_login_at=store.iso(ctx.now)))
    resp = redirect(to)
    _cookie(resp, security.SESSION_COOKIE, token, settings.SESSION_MAX_DAYS * 86400)
    resp.delete_cookie(security.CSRF_COOKIE, path="/", secure=not settings.DEV, httponly=True, samesite="lax")
    return resp


def signup(ctx: Ctx) -> Response:
    if ctx.user:
        return redirect("/app/")
    data = dict(is_open=_signup_open(), invite=settings.SIGNUP_MODE == "invite", email="",
                min_len=settings.PASSWORD_MIN)
    if ctx.request.method != "POST":
        return render(ctx, "signup.html", "Create an account", **data)
    if not data["is_open"]:
        return render(ctx, "signup.html", "Create an account", 403, **data)

    def fail(msg, status=400):
        return render(ctx, "signup.html", "Create an account", status, error=msg, **data)

    f = ctx.form
    data["email"] = f.get("email", "")[:254]
    if not security.allowed(ctx.con, "signup_ip", ctx.ip, settings.SIGNUPS_PER_IP):
        return fail("Too many sign-ups from this connection. Please try again in an hour.", 429)
    if data["invite"] and not hmac.compare_digest(f.get("invite", "").strip().encode(),
                                                  settings.INVITE_CODE.encode()):
        return fail("That invite code is not right.")
    email = security.normalise_email(f.get("email", ""))
    if not email:
        return fail("Enter a valid email address.")
    password = f.get("password", "")
    if problem := security.password_problem(password, email):
        return fail(problem)
    if f.get("understood") != "yes":
        return fail("Tick the box to confirm you understand what the figures are.")
    try:
        with ctx.con.begin_nested():
            user_id = ctx.con.execute(sa.insert(store.users).values(
                email=email, password_hash=security.hash_password(password), plan="free",
                created_at=store.iso(ctx.now))).inserted_primary_key[0]
    except IntegrityError:
        return fail("An account with this email already exists. Sign in instead.")
    return _sign_in(ctx, user_id, "/app/")


def login(ctx: Ctx) -> Response:
    if ctx.user:
        return redirect("/app/")
    nxt = _safe_next(ctx.form.get("next") or ctx.request.query_params.get("next"))
    data = dict(next=nxt, email="", signup_open=_signup_open())
    if ctx.request.method != "POST":
        return render(ctx, "login.html", "Sign in", **data)
    raw_email = ctx.form.get("email", "")
    data["email"] = raw_email[:254]
    email = security.normalise_email(raw_email) or ""
    blocked = (not security.allowed(ctx.con, "login_ip", ctx.ip, settings.LOGIN_FAILS_PER_IP, ctx.now, count=False)
               or (email and not security.allowed(ctx.con, "login_email", email, settings.LOGIN_FAILS_PER_EMAIL,
                                                  ctx.now, count=False)))
    if blocked:
        return render(ctx, "login.html", "Sign in", 429,
                      error="Too many failed attempts. Please wait 15 minutes and try again.", **data)
    row = ctx.con.execute(sa.select(store.users).where(store.users.c.email == email)).first() if email else None
    password = ctx.form.get("password", "")
    if not security.verify_password(row.password_hash if row else None, password):
        security.record(ctx.con, "login_ip", ctx.ip, ctx.now)
        if email:
            security.record(ctx.con, "login_email", email, ctx.now)
        # The same message whether the email is unknown or the password is wrong.
        return render(ctx, "login.html", "Sign in", 401, error="That email and password do not match.", **data)
    if security.needs_rehash(row.password_hash):
        ctx.con.execute(sa.update(store.users).where(store.users.c.id == row.id)
                        .values(password_hash=security.hash_password(password)))
    return _sign_in(ctx, row.id, nxt)


def logout(ctx: Ctx) -> Response:
    security.end_session(ctx.con, ctx.request.cookies.get(security.SESSION_COOKIE))
    resp = redirect("/account/login/", "signed-out")
    resp.delete_cookie(security.SESSION_COOKIE, path="/", secure=not settings.DEV, httponly=True, samesite="lax")
    return resp


def account(ctx: Ctx, error: str = "", status: int = 200) -> Response:
    return render(ctx, "account.html", "Your account", status, error=error,
                  min_len=settings.PASSWORD_MIN)


def change_password(ctx: Ctx) -> Response:
    f = ctx.form
    if not security.allowed(ctx.con, "password_user", str(ctx.user.id), settings.LOGIN_FAILS_PER_EMAIL, ctx.now):
        return account(ctx, "Too many attempts. Please wait 15 minutes and try again.", 429)
    if not security.verify_password(ctx.user.password_hash, f.get("current", "")):
        return account(ctx, "Your current password is not right.", 400)
    if problem := security.password_problem(f.get("new", ""), ctx.user.email):
        return account(ctx, problem, 400)
    ctx.con.execute(sa.update(store.users).where(store.users.c.id == ctx.user.id)
                    .values(password_hash=security.hash_password(f["new"])))
    security.end_all_sessions(ctx.con, ctx.user.id)          # sign out everywhere, then back in here
    return _sign_in(ctx, ctx.user.id, "/account/?msg=password")


def delete_account(ctx: Ctx) -> Response:
    if not security.allowed(ctx.con, "password_user", str(ctx.user.id), settings.LOGIN_FAILS_PER_EMAIL, ctx.now):
        return account(ctx, "Too many attempts. Please wait 15 minutes and try again.", 429)
    if not security.verify_password(ctx.user.password_hash, ctx.form.get("current", "")):
        return account(ctx, "Your password is not right, so nothing was deleted.", 400)
    # Portfolios, holdings, history, notices and sessions go with it (ON DELETE CASCADE).
    ctx.con.execute(sa.delete(store.users).where(store.users.c.id == ctx.user.id))
    resp = redirect("/account/login/", "account-deleted")
    resp.delete_cookie(security.SESSION_COOKIE, path="/", secure=not settings.DEV, httponly=True, samesite="lax")
    return resp


# ------------------------------------------------------------------ portfolios


def _writes_ok(ctx: Ctx) -> bool:
    return security.allowed(ctx.con, "writes_user", str(ctx.user.id), settings.WRITES_PER_USER, ctx.now)


def sparkline(values: list[float], width: int = 560, height: int = 70) -> dict | None:
    """Points for a small SVG line chart (no JavaScript needed)."""
    if len(values) < 2:
        return None
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    pts = [(4 + i * (width - 8) / (len(values) - 1), 4 + (height - 8) * (1 - (v - lo) / span))
           for i, v in enumerate(values)]
    return dict(points=" ".join(f"{x:.1f},{y:.1f}" for x, y in pts), width=width, height=height,
                last=pts[-1], lo=lo, hi=hi)


def dashboard(ctx: Ctx, error: str = "", status: int = 200) -> Response:
    cards = []
    for p in service.list_portfolios(ctx.con, ctx.user.id):
        snap = service.ensure_snapshot(ctx.con, ctx.user, p, ctx.now)
        prev = service.previous_snapshot(ctx.con, p.id, snap["as_of"]) if snap else None
        cards.append(dict(p=p, snap=snap, n=len(service.get_holdings(ctx.con, p.id)),
                          change=explain.change_words(snap["h"]["5"]["sigma"], prev.sigma5) if snap and prev else None))
    alerts = service.user_alerts(ctx.con, ctx.user.id, unread_only=True)
    return render(ctx, "dashboard.html", "Your portfolios", status, cards=cards, error=error,
                  alerts=[dict(a=a, text=explain.alert_text(a)) for a in alerts],
                  can_add=len(cards) < settings.LIMITS.max_portfolios, data_ready=bool(service.run_dates()) and
                  riskmodel.load() is not None)


def create_portfolio(ctx: Ctx) -> Response:
    if not _writes_ok(ctx):
        return dashboard(ctx, "Too many changes in the last hour. Please try again later.", 429)
    try:
        pid = service.create_portfolio(ctx.con, ctx.user, ctx.form.get("name", ""), ctx.now)
    except UserError as e:
        return dashboard(ctx, str(e), 400)
    return redirect(f"/app/portfolios/{pid}/", "created")


def _portfolio(ctx: Ctx):
    try:
        return service.get_portfolio(ctx.con, ctx.user.id, int(ctx.request.path_params["pid"]))
    except (ValueError, OverflowError):
        return None


def portfolio(ctx: Ctx, error: str = "", status: int = 200) -> Response:
    p = _portfolio(ctx)
    if p is None:
        return not_found(ctx)
    rows = service.get_holdings(ctx.con, p.id)
    snap = service.ensure_snapshot(ctx.con, ctx.user, p, ctx.now)
    text, hist, spark = {}, [], None
    if snap:
        prev = service.previous_snapshot(ctx.con, p.id, snap["as_of"])
        same = prev is not None and prev.holdings_hash == service.holdings_hash(rows)
        text = dict(headline=explain.headline(snap), change=explain.change(snap, prev, same),
                    diversification=explain.diversification(snap), concentration=explain.concentration(snap),
                    coverage=explain.coverage(snap), ranges=explain.ranges(snap))
        hist = service.history(ctx.con, p.id)
        spark = sparkline([math.expm1(h.sigma5) * 100 for h in hist])
    by_ticker = {h["ticker"]: h for h in snap["holdings"]} if snap else {}
    model = riskmodel.load()
    return render(ctx, "portfolio.html", p.name, status, p=p, rows=rows, snap=snap, text=text, error=error,
                  by_ticker=by_ticker, history=list(reversed(hist)), spark=spark,
                  can_add=len(rows) < settings.LIMITS.max_holdings, thresholds=settings.ALERT_THRESHOLDS,
                  model_as_of=model.as_of if model else None,
                  data_ready=bool(service.run_dates()) and model is not None,
                  alerts=[dict(a=a, text=explain.alert_text(a)) for a in service.user_alerts(ctx.con, ctx.user.id)
                          if a.portfolio_id == p.id])


def portfolio_action(ctx: Ctx) -> Response:
    """All the small forms on the portfolio page post here, with an `action` field."""
    p = _portfolio(ctx)
    if p is None:
        return not_found(ctx)
    if not _writes_ok(ctx):
        return portfolio(ctx, "Too many changes in the last hour. Please try again later.", 429)
    f, action, here = ctx.form, ctx.form.get("action"), f"/app/portfolios/{p.id}/"
    try:
        if action == "set-holding":
            service.set_holding(ctx.con, ctx.user, p, f.get("ticker", ""), f.get("amount", ""), f.get("unit", ""))
            return redirect(here, "saved")
        if action == "remove-holding":
            service.delete_holding(ctx.con, p, int(f.get("holding", "0")))
            return redirect(here, "removed")
        if action == "rename":
            ctx.con.execute(sa.update(store.portfolios).where(store.portfolios.c.id == p.id)
                            .values(name=service.clean_name(f.get("name", ""))))
            return redirect(here, "saved")
        if action == "alerts":
            threshold = int(f.get("threshold", "0"))
            if threshold not in settings.ALERT_THRESHOLDS:
                raise UserError("Choose one of the listed thresholds.")
            ctx.con.execute(sa.update(store.portfolios).where(store.portfolios.c.id == p.id)
                            .values(alert_threshold=threshold, alerts_enabled=f.get("enabled") == "yes"))
            return redirect(here, "saved")
        if action == "delete":
            ctx.con.execute(sa.delete(store.portfolios).where(store.portfolios.c.id == p.id))
            return redirect("/app/", "deleted")
    except UserError as e:
        return portfolio(ctx, str(e), 400)
    except ValueError:
        pass
    return portfolio(ctx, "That request was not understood.", 400)


def import_page(ctx: Ctx, error: str = "", status: int = 200, preview: dict | None = None) -> Response:
    """Import holdings from a brokerage export (CSV) or a pasted list. Two steps:
    'preview' reads the input and shows what would be saved; 'confirm' saves it."""
    p = _portfolio(ctx)
    if p is None:
        return not_found(ctx)
    f = ctx.form
    data = dict(p=p, n_now=len(service.get_holdings(ctx.con, p.id)), max_kb=importer.MAX_BYTES // 1024,
                text=f.get("text", "") if not f.get("file_text") else "", plain_unit=f.get("plain_unit", "shares"),
                mode=f.get("mode", "add"), weight_total=f.get("weight_total", ""), preview=preview)
    title = f"Import holdings into {p.name}"
    if ctx.request.method != "POST" or error:
        return render(ctx, "import.html", title, status, error=error, **data)
    if not _writes_ok(ctx):
        return render(ctx, "import.html", title, 429, error="Too many changes in the last hour. Please try again later.",
                      **data)
    try:
        if f.get("step") == "confirm":
            importer.apply(ctx.con, ctx.user, p, f.get("rows", ""), f.get("mode", ""))
            return redirect(f"/app/portfolios/{p.id}/", "imported")
        if f.get("file_error"):
            raise UserError(f["file_error"])
        source = f.get("file_text") or f.get("text", "")
        total = service.parse_amount(f["weight_total"]) if f.get("weight_total", "").strip() else None
        parsed = importer.parse(source, f.get("plain_unit", "shares"), total)
        data["preview"] = importer.plan(ctx.con, p, parsed, f.get("mode", "add"))
    except UserError as e:
        return render(ctx, "import.html", title, 400, error=str(e), **data)
    return render(ctx, "import.html", title, **data)


def history_csv(ctx: Ctx) -> Response:
    p = _portfolio(ctx)
    if p is None:
        return not_found(ctx)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["as_of", "risk_score", "value_usd", "sigma_1_week", "sigma_1_month", "holdings_changed"])
    last = None
    for h in service.history(ctx.con, p.id):
        w.writerow([h.as_of, h.score, f"{h.value:.2f}", f"{h.sigma5:.6f}", f"{h.sigma21:.6f}",
                    int(last is not None and last != h.holdings_hash)])
        last = h.holdings_hash
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="portfolio-{p.id}-history.csv"'})


def read_alert(ctx: Ctx) -> Response:
    try:
        service.mark_alert_read(ctx.con, ctx.user.id, int(ctx.request.path_params["aid"]), ctx.now)
    except ValueError:
        pass
    return redirect(_safe_next(ctx.form.get("next")))


# ------------------------------------------------------------------ public pages


def market(ctx: Ctx) -> Response:
    o = service.market_overview()
    spark = sparkline([math.expm1(s5) * 100 for _, s5, _ in o["spy_history"]]) if o else None
    return render(ctx, "market.html", "Market risk today: estimated swings for stocks, bonds and sectors",
                  description="How much US stocks, bonds, gold and each market sector are estimated to swing over "
                              "the next week and month, in plain English. Updated after each market close. "
                              "Estimates of risk, not predictions of direction.",
                  index=True, o=o, text=explain.market(o) if o else [], spark=spark)


def method(ctx: Ctx) -> Response:
    path = config.REPORT_DIR / "portfolio_validation.json"
    check = json.loads(path.read_text()) if path.exists() else None
    return render(ctx, "method.html", "How portfolio risk is estimated",
                  description="How we combine volatility forecasts for single stocks and funds into one portfolio "
                              "figure, why correlation matters, how it was tested and where it can go wrong.",
                  index=True, check=check, levels=risk.LEVELS, window=riskmodel.WINDOW,
                  shrink=riskmodel.SHRINK,
                  labels={"5": "Next week (5 trading days)", "21": "Next month (21 trading days)"}, app_key=f"corr_shrink_{riskmodel.SHRINK:.1f}")


def routes() -> list[Route]:
    """Every URL the app answers. Kept as a list so another server module can include them."""
    return [
        Route("/market/", view(market, login=False), methods=["GET"]),
        Route("/methodology/portfolio-risk/", view(method, login=False), methods=["GET"]),
        Route("/account/signup/", view(signup, login=False), methods=["GET", "POST"]),
        Route("/account/login/", view(login, login=False), methods=["GET", "POST"]),
        Route("/account/logout/", view(logout, login=False), methods=["POST"]),
        Route("/account/", view(account), methods=["GET"]),
        Route("/account/password/", view(change_password), methods=["POST"]),
        Route("/account/delete/", view(delete_account), methods=["POST"]),
        Route("/app/", view(dashboard), methods=["GET"]),
        Route("/app/portfolios/", view(create_portfolio), methods=["POST"]),
        Route("/app/portfolios/{pid:int}/", view(portfolio), methods=["GET"]),
        Route("/app/portfolios/{pid:int}/", view(portfolio_action), methods=["POST"]),
        Route("/app/portfolios/{pid:int}/import/", view(import_page), methods=["GET"]),
        Route("/app/portfolios/{pid:int}/import/", view(import_page, upload=True), methods=["POST"]),
        Route("/app/portfolios/{pid:int}/history.csv", view(history_csv), methods=["GET"]),
        Route("/app/alerts/{aid:int}/read/", view(read_alert), methods=["POST"]),
    ]
