"""The web server for the signed-in app.

    python -m tremor.site                                   # build the public scorecard pages
    TREMOR_DEV=1 TREMOR_SIGNUP=open uvicorn tremor.webapp.server:app --port 8000

It answers the app's own pages (see views.routes), the email waitlist
(see tremor/web.py), and hands out the static pages (home, scorecard, about,
privacy) for everything else, so one process serves the whole product.
"""
from __future__ import annotations

from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from .. import config, web
from . import settings, views

STATIC = Path(__file__).resolve().parent.parent / "static"
PRIVATE = ("/app/", "/account/", "/waitlist/")   # never cached or indexed


class SecurityHeaders(BaseHTTPMiddleware):
    """Browser-side protections added to every response."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        h.setdefault("X-Frame-Options", "DENY")                 # the site cannot be framed (clickjacking)
        # Only our own files may load: no inline scripts, no third-party code.
        h.setdefault("Content-Security-Policy",
                     "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        if not settings.DEV:
            h.setdefault("Strict-Transport-Security", "max-age=31536000")   # always use HTTPS
        if request.url.path.startswith(PRIVATE):
            h["Cache-Control"] = "no-store"                     # never keep private pages in a shared cache
            h["X-Robots-Tag"] = "noindex"
        return response


def create_app() -> Starlette:
    routes = views.routes() + web.routes() + [
        Mount("/static", app=StaticFiles(directory=STATIC), name="static"),
        Mount("/", app=StaticFiles(directory=config.SITE_DIR, html=True, check_dir=False), name="site"),
    ]
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)])


app = create_app()
