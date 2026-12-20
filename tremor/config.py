"""Central settings. Change things here, not scattered through the code."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "tremor.sqlite"
REPORT_DIR = ROOT / "reports"

START_DATE = "2005-01-01"          # includes the 2008 crisis, a key stress test

# Major ETFs: broad market, sectors, bonds, commodities, international.
ETFS = [
    "SPY", "QQQ", "IWM", "DIA", "VTI", "VOO", "VEA", "VWO", "EFA", "EEM",
    "XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLU", "XLB", "XLRE", "XLC",
    "TLT", "IEF", "SHY", "AGG", "BND", "LQD", "HYG", "TIP",
    "GLD", "SLV", "USO", "VNQ", "ARKK", "SMH", "SCHD", "VIG", "VUG", "VTV",
]
# Not forecast targets. Used only as model inputs (market-wide fear gauge).
AUX_TICKERS = ["^VIX"]

HORIZONS = [5, 21]                 # forecast the next week and next month (trading days)
TRADING_DAYS = 252
MIN_HISTORY = 504                  # ~2 years of data before we forecast a ticker

# ------------------------------------------------ live forecasts and scorecard
import os as _os

# The forecast ledger is the product's track record. Unlike the price database it
# can NEVER be rebuilt, so it lives in its own file. Back it up.
LEDGER_PATH = Path(_os.environ.get("TREMOR_LEDGER", DATA_DIR / "ledger.sqlite"))
SITE_DIR = Path(_os.environ.get("TREMOR_SITE_DIR", ROOT / "site_build"))

# Where prices come from. "yahoo" is free but unofficial and not licensed for
# commercial use; swap in a licensed feed before launch (see tremor/sources.py).
PRICE_SOURCE = _os.environ.get("TREMOR_PRICE_SOURCE", "yahoo")

# Public site. The product name is set in one place. How it is described: "risk weather"
# for a portfolio (how rough the ride may get), never "we forecast the market".
SITE_NAME = _os.environ.get("TREMOR_SITE_NAME", "Squallcast")
SITE_URL = _os.environ.get("TREMOR_SITE_URL", "https://example.com").rstrip("/")

# Search engine ownership checks (tremor/seo.py, docs/search-console.md). Empty = not shown.
# The meta tags are written into the built pages, so set these where the pages are built
# (GitHub Actions variables). The HTML file is answered by the server, so set it on Render.
GOOGLE_SITE_VERIFICATION = _os.environ.get("TREMOR_GOOGLE_SITE_VERIFICATION", "")
BING_SITE_VERIFICATION = _os.environ.get("TREMOR_BING_SITE_VERIFICATION", "")
GOOGLE_VERIFICATION_FILE = _os.environ.get("TREMOR_GOOGLE_VERIFICATION_FILE", "")

MARKET_TZ = "America/New_York"

# ------------------------------------------------ landing page and waitlist
# Who is behind the site (shown on the About page; real names build trust on finance sites).
FOUNDER_NAME = _os.environ.get("TREMOR_FOUNDER_NAME", "Borna")
# Public contact address (About page, privacy requests, footer). Swap for a domain mailbox later.
CONTACT_EMAIL = _os.environ.get("TREMOR_CONTACT_EMAIL", "bornapanahi@gmail.com")

# Waitlist signups live in their own small SQLite file, separate from prices and the ledger.
WAITLIST_DB = Path(_os.environ.get("TREMOR_WAITLIST_DB", DATA_DIR / "waitlist.sqlite"))

# Outgoing email (the confirmation link). Any SMTP provider works. If SMTP_HOST is
# empty, emails are written to data/outbox/ instead of being sent (for local testing).
SMTP_HOST = _os.environ.get("TREMOR_SMTP_HOST", "")
SMTP_PORT = int(_os.environ.get("TREMOR_SMTP_PORT", "587"))
SMTP_USER = _os.environ.get("TREMOR_SMTP_USER", "")
SMTP_PASSWORD = _os.environ.get("TREMOR_SMTP_PASSWORD", "")
MAIL_FROM = _os.environ.get("TREMOR_MAIL_FROM", "")
OUTBOX_DIR = Path(_os.environ.get("TREMOR_OUTBOX_DIR", DATA_DIR / "outbox"))


def sqlalchemy_url(url: str) -> str:
    """Accept a database URL exactly as hosts print it. Neon and others give
    postgresql://... (or postgres://...); SQLAlchemy needs the driver named."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url
