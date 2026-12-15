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

# Public site. The final product name is undecided, so it is set in one place.
SITE_NAME = _os.environ.get("TREMOR_SITE_NAME", "Tremor")
SITE_URL = _os.environ.get("TREMOR_SITE_URL", "https://example.com").rstrip("/")

MARKET_TZ = "America/New_York"
