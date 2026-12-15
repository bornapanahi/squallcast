"""The small web server: serves the built static site and handles the waitlist form.

    python -m tremor.site                       # build the pages into site_build/
    uvicorn tremor.web:app --port 8000          # then open http://localhost:8000/

Almost every page is a plain HTML file made by tremor/site.py. Only the waitlist
needs code that runs on each request (saving an email, confirming, unsubscribing),
so that is all this server does besides handing out the static files.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict, deque

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import config, mailer, waitlist
from .site import Page, make_env

log = logging.getLogger("tremor.web")

RATE_LIMIT = 5             # signups per address (IP) ...
RATE_WINDOW = 3600         # ... per hour
_hits: dict[str, deque] = defaultdict(deque)
_env = make_env()


def _too_many(ip: str) -> bool:
    now = time.monotonic()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


def _page(request: Request, title: str, heading: str, body: str, status: int = 200, form=False,
          error: str = "", email: str = "") -> HTMLResponse:
    """Render a small message page. These pages are never indexed by search engines."""
    p = Page(request.url.path, f"{title} | {config.SITE_NAME}", f"{title}.", "message.html", index=False)
    html = _env.get_template("message.html").render(
        page=p, heading=heading, body=body, form=form, error=error, email=email,
        consent_text=waitlist.consent_text())
    return HTMLResponse(html, status_code=status)


def _confirmation_email(email: str, token: str):
    name = config.SITE_NAME
    unsub = waitlist.unsubscribe_url(token)
    body = _env.get_template("email_confirm.txt").render(
        confirm_url=waitlist.confirm_url(token), unsubscribe_url=unsub, days=waitlist.PENDING_DAYS,
        consent_text=waitlist.consent_text())
    return mailer.build(email, f"Confirm your spot on the {name} waitlist", body, headers={
        "List-Unsubscribe": f"<{unsub}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",   # lets mail apps show a one-click button
    })


CHECK_INBOX = ("If that address can receive email, a confirmation link is on its way. Click it to join the "
               "list. Nothing else will be sent until you do. If it doesn't arrive in a few minutes, check "
               "your spam folder.")


async def join(request: Request) -> HTMLResponse:
    form = await request.form()
    raw = str(form.get("email", ""))[:300]
    # A hidden field real people never see or fill in. Bots fill in every field.
    if form.get("website"):
        return _page(request, "Check your inbox", "Check your inbox", CHECK_INBOX)
    ip = request.client.host if request.client else "unknown"
    if _too_many(ip):
        return _page(request, "Too many tries", "Too many tries",
                     "Too many signups from this connection in the last hour. Please try again later.", 429)
    with waitlist.connect() as con:
        result = waitlist.signup(con, raw, consent=form.get("consent") == "yes",
                                 source=str(form.get("source", "")))
    if result.outcome == "invalid":
        return _page(request, "Join the waitlist", "That email address doesn't look right",
                     "Please check it and try again.", 400, form=True, error="Enter a valid email address.",
                     email=raw)
    if result.outcome == "no_consent":
        return _page(request, "Join the waitlist", "One more step",
                     "We only email people who say yes. Tick the box to join.", 400, form=True,
                     error="Tick the box to agree to receive emails.", email=raw)
    if result.outcome == "send_confirmation":
        try:
            where = mailer.send(_confirmation_email(result.email, result.token))
            log.info("confirmation email sent via %s", "smtp" if where == "smtp" else "outbox")
        except Exception:   # never show an error that reveals whether an address is on the list
            log.exception("could not send confirmation email")
    return _page(request, "Check your inbox", "Check your inbox", CHECK_INBOX)


async def confirm(request: Request) -> HTMLResponse:
    with waitlist.connect() as con:
        ok = waitlist.confirm(con, request.query_params.get("t"))
    if ok:
        return _page(request, "You're on the list", "You're on the list",
                     f"Thanks for confirming. We'll email you when {config.SITE_NAME} opens. Every email has a "
                     "one-click unsubscribe link.")
    return _page(request, "Link expired", "This link has expired",
                 f"Confirmation links stop working after {waitlist.PENDING_DAYS} days, or once you unsubscribe. "
                 "You can sign up again below.", 404, form=True)


async def unsubscribe(request: Request) -> HTMLResponse:
    token = request.query_params.get("t")
    if request.method == "POST":
        if not token:
            token = str((await request.form()).get("t", ""))
        with waitlist.connect() as con:
            waitlist.unsubscribe(con, token)
        # Same answer either way: the address is not on the list any more.
        return _page(request, "Unsubscribed", "You're unsubscribed",
                     "Your email address has been deleted from our list. You won't hear from us again.")
    # Opening the link only shows a button. Some email scanners open every link in a
    # message, and they must not be able to unsubscribe people by accident.
    p = Page(request.url.path, f"Unsubscribe | {config.SITE_NAME}", "Unsubscribe.", "unsubscribe.html", index=False)
    return HTMLResponse(_env.get_template("unsubscribe.html").render(page=p, token=token or ""))


class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Content-Security-Policy",
                                    "default-src 'self'; frame-ancestors 'none'; form-action 'self'")
        if request.url.path.startswith("/waitlist/"):
            response.headers["X-Robots-Tag"] = "noindex"
            response.headers["Cache-Control"] = "no-store"
        return response


def create_app() -> Starlette:
    routes = [
        Route("/waitlist/", join, methods=["POST"]),
        Route("/waitlist/confirm/", confirm, methods=["GET"]),
        Route("/waitlist/unsubscribe/", unsubscribe, methods=["GET", "POST"]),
        Mount("/", app=StaticFiles(directory=config.SITE_DIR, html=True, check_dir=False)),
    ]
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)])


app = create_app()
