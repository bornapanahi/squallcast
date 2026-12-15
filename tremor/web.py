"""The waitlist's request handlers: saving an email, confirming it, unsubscribing.

These routes are served by the one product server, tremor/webapp/server.py,
together with the signed-in app and the static pages built by tremor/site.py:

    python -m tremor.site                                # build the pages into site_build/
    uvicorn tremor.webapp.server:app --port 8000         # then open http://localhost:8000/

`tremor.web:app` is the same server under its older name, so either command works.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict, deque

from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.routing import Route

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
    from .webapp.views import client_ip       # honours TREMOR_TRUST_PROXY behind the host's proxy
    ip = client_ip(request)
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


def routes() -> list[Route]:
    """The waitlist URLs, for the product server to include."""
    return [
        Route("/waitlist/", join, methods=["POST"]),
        Route("/waitlist/confirm/", confirm, methods=["GET"]),
        Route("/waitlist/unsubscribe/", unsubscribe, methods=["GET", "POST"]),
    ]


def create_app():
    """The whole product server (app, waitlist and static pages). See tremor/webapp/server.py."""
    from .webapp.server import create_app as _create
    return _create()


def __getattr__(name):
    # `tremor.web:app` still works, built on first use. (Building it at import time
    # would be a circular import, because the product server imports this module.)
    if name == "app":
        return create_app()
    raise AttributeError(name)
