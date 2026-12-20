"""Search engine setup: ownership checks for Google and Bing, and a live-site checkup.

Proving ownership (verification) lets you use Google Search Console and Bing Webmaster
Tools: submit the sitemap, ask for pages to be crawled, and see search reports. It does
not raise rankings by itself. Guide: docs/search-console.md.

Two ways to prove ownership, both set with environment variables so no code changes:

    TREMOR_GOOGLE_VERIFICATION_FILE=google1234abcd.html   # on Render: the server answers
                                                          # /google1234abcd.html itself
    TREMOR_GOOGLE_SITE_VERIFICATION=<token>               # GitHub Actions variable: a
    TREMOR_BING_SITE_VERIFICATION=<token>                 # <meta> tag on every page

The whole <meta ...> tag can be pasted instead of just the token; the token is taken out.

    python -m tremor.seo check https://squallcast.onrender.com   # check the live site
    python -m tremor.seo built-url site_build --expect URL      # pages built for URL?
"""
from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import config

PLACEHOLDER_URL = "https://example.com"
_TOKEN = re.compile(r"^[A-Za-z0-9_\-]{8,200}$")
_GOOGLE_FILE = re.compile(r"^google[0-9a-z]{4,64}\.html$")
_CONTENT = re.compile(r"""content\s*=\s*["']([^"']*)["']""", re.I)


def clean_token(raw: str | None) -> str:
    """A verification token from what someone pasted: the token alone or the whole meta tag.
    Anything that doesn't look like a token gives "" (no tag is shown)."""
    raw = (raw or "").strip()
    m = _CONTENT.search(raw)
    if m:
        raw = m.group(1).strip()
    return raw if _TOKEN.match(raw) else ""


def clean_google_file(raw: str | None) -> str:
    """The Google verification file name (google<letters and digits>.html), from the name,
    a path or the full URL. Anything else gives ""."""
    raw = (raw or "").strip().rsplit("/", 1)[-1].lower()
    return raw if _GOOGLE_FILE.match(raw) else ""


def verification_tags() -> list[dict]:
    """The ownership meta tags to put in <head>. Called at render time, so templates that
    are cached still pick up the current setting."""
    google = clean_token(config.GOOGLE_SITE_VERIFICATION)
    bing = clean_token(config.BING_SITE_VERIFICATION)
    out = []
    if google:
        out.append({"name": "google-site-verification", "content": google})
    if bing:
        out.append({"name": "msvalidate.01", "content": bing})
    return out


def is_placeholder(url: str | None = None) -> bool:
    url = (url if url is not None else config.SITE_URL).rstrip("/")
    return url in ("", PLACEHOLDER_URL)


def origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}".lower()


def canonical_of(html: str) -> str | None:
    m = re.search(r'<link rel="canonical" href="([^"]+)"', html)
    return m.group(1) if m else None


def built_site_url(site_dir: Path) -> str | None:
    """The address a built site was made for, read from its home page's canonical link."""
    home = Path(site_dir) / "index.html"
    if not home.is_file():
        return None
    url = canonical_of(home.read_text(encoding="utf-8"))
    return origin(url) if url else None


# ------------------------------------------------------------------ live checkup


def _fetch(url: str) -> tuple[int, str, dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "site-checkup/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:      # a sleeping free server can take ~1 min
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)


def check(base_url: str, google_file: str = "", fetch=_fetch, max_pages: int = 8) -> list[tuple[bool, str]]:
    """Checks a live site the way a search engine sees it. Returns (passed, message) lines."""
    base = base_url.rstrip("/")
    site = origin(base)
    results: list[tuple[bool, str]] = []

    def add(ok, msg):
        results.append((bool(ok), msg))

    status, home, headers = fetch(base + "/")
    add(status == 200, f"home page answers ({status})")
    if status != 200:
        return results
    canon = canonical_of(home)
    add(canon and origin(canon) == site,
        f"home page canonical link points at this site ({canon})" if canon and origin(canon) == site else
        f"home page canonical link is {canon!r}, not {site}/. Set TREMOR_SITE_URL on GitHub and re-run "
        "the Daily forecast workflow")
    noindex = 'name="robots" content="noindex' in home or "noindex" in headers.get("x-robots-tag", "").lower()
    add(not noindex, "home page may be indexed (no noindex)" if not noindex else "home page says noindex")
    has_meta = 'name="google-site-verification"' in home
    gfile = clean_google_file(google_file)
    if gfile:
        s, body, _ = fetch(f"{base}/{gfile}")
        add(s == 200 and gfile in body, f"Google verification file /{gfile} answers ({s})")
    add(True, "Google verification meta tag is on the home page" if has_meta else
        "no Google verification meta tag on the home page (fine if you use the HTML file method)")

    s, robots, _ = fetch(base + "/robots.txt")
    add(s == 200, f"robots.txt answers ({s})")
    blocked = re.search(r"(?im)^disallow:\s*/\s*$", robots or "")
    add(not blocked, "robots.txt does not block the whole site" if not blocked else "robots.txt blocks everything")
    m = re.search(r"(?im)^sitemap:\s*(\S+)", robots or "")
    sm_url = m.group(1) if m else base + "/sitemap.xml"
    add(m and origin(sm_url) == site, f"robots.txt names the sitemap on this site ({sm_url})" if m else
        "robots.txt has no Sitemap line")

    s, sm, _ = fetch(base + "/sitemap.xml")
    locs = re.findall(r"<loc>([^<]+)</loc>", sm or "")
    add(s == 200 and locs, f"sitemap.xml answers with {len(locs)} pages ({s})")
    off = [u for u in locs if origin(u) != site]
    add(not off, "every sitemap address is on this site" if not off else
        f"{len(off)} sitemap addresses point elsewhere, e.g. {off[0]}")
    for u in [u for u in locs if origin(u) == site][:max_pages]:
        path = urlsplit(u).path or "/"
        s, html, hdr = fetch(base + path)
        c = canonical_of(html) if s == 200 else None
        ok = s == 200 and c == u and 'content="noindex' not in html and "noindex" not in hdr.get("x-robots-tag", "")
        add(ok, f"{path} answers, is indexable and canonical to itself" if ok else
            f"{path}: status {s}, canonical {c!r}")
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tremor.seo", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check the live site the way a search engine sees it")
    c.add_argument("url", nargs="?", default=None, help="the site's address (default: TREMOR_SITE_URL)")
    c.add_argument("--google-file", default="", help="the google....html file name, if you used that method")
    b = sub.add_parser("built-url", help="stop if built pages were made for a different address")
    b.add_argument("site_dir")
    b.add_argument("--expect", default=None, help="the address they should use (default: TREMOR_SITE_URL)")
    a = ap.parse_args(argv)

    if a.cmd == "check":
        url = a.url or config.SITE_URL
        if is_placeholder(url):
            print("Give the site's address, for example: python -m tremor.seo check https://squallcast.onrender.com")
            return 2
        results = check(url, google_file=a.google_file)
        for ok, msg in results:
            print(("PASS  " if ok else "FAIL  ") + msg)
        failed = sum(1 for ok, _ in results if not ok)
        print(f"\n{len(results) - failed} passed, {failed} failed")
        return 1 if failed else 0

    expect = (a.expect or config.SITE_URL).rstrip("/")
    built = built_site_url(Path(a.site_dir))
    if is_placeholder(expect):
        print("TREMOR_SITE_URL is not set, so the pages can't be checked against it.")
        return 1
    if built != origin(expect):
        print(f"These pages were built for {built}, but the site is {origin(expect)}.\n"
              "Search engines would be sent to the wrong address. Run the 'Daily forecast' workflow "
              "instead (Actions > Daily forecast > Run workflow): it rebuilds the pages with the new address "
              "and sends them to the live site.")
        return 1
    print(f"Pages were built for {built}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
