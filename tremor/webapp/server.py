"""The web server for the signed-in app.

    python -m tremor.site                                   # build the public scorecard pages
    TREMOR_DEV=1 TREMOR_SIGNUP=open uvicorn tremor.webapp.server:app --port 8000

It answers the app's own pages (see views.routes), the email waitlist
(see tremor/web.py), and hands out the static pages (home, scorecard, about,
privacy) for everything else, so one process serves the whole product.
"""
from __future__ import annotations

import contextlib
import logging
import os
import tarfile
import tempfile
import threading
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import config, publish, seo, web
from . import settings, views

STATIC = Path(__file__).resolve().parent.parent / "static"
log = logging.getLogger("tremor.server")
PRIVATE = ("/app/", "/account/", "/waitlist/", "/internal/")   # never cached or indexed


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


async def healthz(request: Request) -> Response:
    """For the host's health check: answers as soon as the server is up, even before
    the first day's pages have been published."""
    return PlainTextResponse("ok")


async def publish_bundle(request: Request) -> Response:
    """Receives the daily bundle from GitHub Actions (see tremor/publish.py)."""
    if not publish.token_ok(request.headers.get("authorization")):
        return PlainTextResponse("Not Found", status_code=404)     # don't advertise the route
    size = int(request.headers.get("content-length") or 0)
    if size > publish.MAX_UPLOAD:
        return PlainTextResponse("bundle too large", status_code=413)
    config.LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".upload-", suffix=".tar.gz", dir=config.LEDGER_PATH.parent)
    try:
        received = 0
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                received += len(chunk)
                if received > publish.MAX_UPLOAD:
                    return PlainTextResponse("bundle too large", status_code=413)
                f.write(chunk)
        force = request.query_params.get("force") == "1"
        try:
            result = await run_in_threadpool(publish.apply_bundle, Path(tmp), force)
        except (publish.Refused, tarfile.TarError, OSError) as e:
            log.warning("publish refused: %s", e)
            return PlainTextResponse(f"refused: {e}", status_code=409)
        log.info("published: %s", result)
        return JSONResponse(result)
    finally:
        Path(tmp).unlink(missing_ok=True)


async def account_backup(request: Request) -> Response:
    """A consistent copy of the account and waitlist databases, for the backup job."""
    if not publish.token_ok(request.headers.get("authorization")):
        return PlainTextResponse("Not Found", status_code=404)
    data = await run_in_threadpool(publish.app_backup_bytes)
    return Response(data, media_type="application/gzip")


class PublicPages(StaticFiles):
    """The built public pages. Before the first daily bundle arrives on a new
    server there are none yet, so say so instead of failing."""

    async def __call__(self, scope, receive, send):
        if not Path(config.SITE_DIR).is_dir():
            response = PlainTextResponse("This site is being set up. Please check back soon.", status_code=503)
            await response(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def _bootstrap() -> None:
    try:
        log.warning("startup data: %s", publish.bootstrap())
    except Exception:
        log.exception("could not load the stored bundle at startup; waiting for the next daily publish")


@contextlib.asynccontextmanager
async def lifespan(app):
    # A server without a lasting disk starts empty: load the newest daily bundle in the
    # background, so the health check answers at once.
    threading.Thread(target=_bootstrap, name="bootstrap", daemon=True).start()
    yield


def google_file_route() -> list[Route]:
    """Google Search Console's HTML-file ownership check: answers /google<code>.html
    with the one line Google expects, when TREMOR_GOOGLE_VERIFICATION_FILE is set."""
    name = seo.clean_google_file(config.GOOGLE_VERIFICATION_FILE)
    if not name:
        return []

    async def answer(request: Request) -> Response:
        return Response(f"google-site-verification: {name}", media_type="text/html")
    return [Route(f"/{name}", answer, methods=["GET", "HEAD"])]


def create_app() -> Starlette:
    routes = google_file_route() + [
        Route("/healthz", healthz),
        Route("/internal/publish", publish_bundle, methods=["POST"]),
        Route("/internal/backup", account_backup, methods=["GET"]),
    ] + views.routes() + web.routes() + [
        Mount("/static", app=StaticFiles(directory=STATIC), name="static"),
        Mount("/", app=PublicPages(directory=config.SITE_DIR, html=True, check_dir=False), name="site"),
    ]
    return Starlette(routes=routes, middleware=[Middleware(SecurityHeaders)], lifespan=lifespan)


app = create_app()
