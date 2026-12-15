"""Price data sources, behind one small interface so the feed can be swapped.

Why this exists: the free Yahoo Finance feed is fine for research, but it is
unofficial, has gaps for delisted companies (survivorship bias) and its terms do
not allow commercial use. Before launch we need a licensed feed (for example
Tiingo, EODHD, Polygon or Norgate). Adding one means writing a class with a
`fetch` method that returns the same long table, then setting
TREMOR_PRICE_SOURCE. Nothing else in the code has to change.
"""
from __future__ import annotations

import pandas as pd

from . import config

COLUMNS = ["ticker", "date", "open", "high", "low", "close", "volume"]


class PriceSource:
    """Base class. `fetch` returns long rows with COLUMNS, dates as yyyy-mm-dd,
    prices adjusted for splits and dividends."""
    name = "base"
    licensed_for_commercial_use = False
    note = ""

    def fetch(self, tickers: list[str], start: str) -> pd.DataFrame:  # pragma: no cover
        raise NotImplementedError


class YahooSource(PriceSource):
    name = "yahoo"
    licensed_for_commercial_use = False
    note = ("Yahoo Finance via yfinance. Free and unofficial. Not licensed for "
            "commercial use. Missing many delisted companies.")

    def fetch(self, tickers, start):
        from . import ingest            # imported here so tests need no network library
        return ingest.download(tickers, start)


class FrameSource(PriceSource):
    """Serves prices from an in-memory table. Used by tests and for replaying
    a vendor's flat-file export."""
    name = "frame"

    def __init__(self, frame: pd.DataFrame, name: str = "frame"):
        self.frame = frame[COLUMNS].copy()
        self.name = name

    def fetch(self, tickers, start):
        f = self.frame
        return f[f["ticker"].isin(tickers) & (f["date"] >= start)].copy()


_REGISTRY = {"yahoo": YahooSource}


def register(name: str, cls) -> None:
    _REGISTRY[name] = cls


def get_source(name: str | None = None) -> PriceSource:
    name = name or config.PRICE_SOURCE
    if name not in _REGISTRY:
        raise ValueError(f"unknown price source {name!r}; known: {sorted(_REGISTRY)}")
    return _REGISTRY[name]()
