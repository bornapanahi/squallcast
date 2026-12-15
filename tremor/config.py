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
