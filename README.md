# Tremor Risk: forecasting engine

Forecasts **how much** prices are likely to move (volatility), not **which way**.
No buy or sell signals. Outputs are statistical estimates, not advice.

This repo covers build steps 1 to 3: data pipeline, baseline models, walk-forward backtest.

## Quick start

```bash
pip install -r requirements.txt
python -m tremor.ingest        # download prices into data/tremor.sqlite (~5 min)
python -m pytest tests -q      # leakage tests
python -m tremor.backtest      # full walk-forward backtest (~6 min on 4 cores)
python -m tremor.backtest --reuse   # re-score saved forecasts without refitting
python -m tremor.ingest --days 10   # daily top-up
```

## What is in here

| File | Job |
|---|---|
| `tremor/config.py` | Settings: ETF list, start date, horizons |
| `tremor/universe.py` | S&P 500 membership **by date** (who was in the index when) |
| `tremor/ingest.py` | Downloads daily prices into SQLite |
| `tremor/features.py` | Model inputs (past only) and targets (future only) |
| `tremor/models.py` | Historical vol, EWMA, GARCH(1,1), HAR regression, LightGBM |
| `tremor/evaluate.py` | QLIKE score, significance test, range calibration |
| `tremor/backtest.py` | Runs everything walk-forward and prints the report |
| `tests/test_no_leakage.py` | Proves forecasts do not change when the future changes |

## How the backtest stays honest

- **Walk-forward only.** Every forecast is made with data available that day. GARCH is
  re-estimated each quarter, the learned models once a year, always on the past.
- **Purged training.** A 21-day target needs 21 future days, so the last 21 days before
  each retrain are left out of training. Their answers were not known yet.
- **Leakage test.** We build forecasts twice, once with the future cut off. They must match
  exactly. Breaking the purge on purpose makes the test fail, so the test has teeth.
- **No tuning on test data.** LightGBM settings were fixed before the first run.
- **Same rows for every model.** Scores are compared on identical forecasts.

## Results (out of sample, Jan 2008 to Dec 2026, about 2 million forecasts)

Score is QLIKE, the standard loss for volatility forecasts. Lower is better.
"vs GARCH" is the % difference in QLIKE. Negative means better than GARCH.
|t| above about 2 means the gap is unlikely to be luck.

**Next 5 trading days**

| Model | QLIKE | vs GARCH | t-stat | 90% range held |
|---|---|---|---|---|
| Historical vol, 21 days | 0.653 | +22.3% | 11.4 | 90.0% |
| Historical vol, 63 days | 0.593 | +11.0% | 3.4 | 90.0% |
| EWMA | 0.575 | +7.8% | 5.0 | 90.0% |
| **GARCH(1,1)** | 0.534 | 0 | | 90.1% |
| HAR regression | 0.512 | -4.1% | -2.0 | 89.7% |
| LightGBM | 0.521 | -2.5% | -1.0 | 89.9% |
| Blend (GARCH + HAR + LightGBM) | **0.490** | **-8.2%** | **-6.2** | 89.9% |

**Next 21 trading days**

| Model | QLIKE | vs GARCH | t-stat | 90% range held |
|---|---|---|---|---|
| Historical vol, 21 days | 0.497 | +41.7% | 7.6 | 89.7% |
| Historical vol, 63 days | 0.425 | +21.1% | 1.6 | 89.7% |
| EWMA | 0.411 | +17.1% | 3.2 | 89.7% |
| **GARCH(1,1)** | 0.351 | 0 | | 89.9% |
| HAR regression | 0.341 | -2.9% | -0.5 | 89.4% |
| LightGBM | 0.364 | +3.7% | 1.3 | 89.6% |
| Blend (GARCH + HAR + LightGBM) | **0.320** | **-8.8%** | **-3.3** | 89.6% |

"90% range held" = how often the real move landed inside our 90% range, with the range
width calibrated walk-forward from past misses only. Target is 90%.

### What this says, plainly

1. **GARCH clearly beats the naive baselines** (by 8% to 42%).
2. **On its own, neither learned model reliably beats GARCH.** LightGBM is within noise at
   5 days and slightly *worse* at 21 days. HAR is borderline at 5 days and within noise at 21.
3. **A plain average of the three does beat GARCH**, by about 8% to 9%, and the gap is
   statistically solid. It won in 18 of 19 years at 5 days and 17 of 19 at 21 days. The models make different
   mistakes, so averaging cancels some of them.
4. **Calibration is good on average, weaker in crises.** Ranges held close to 90% overall,
   but only 82% to 83% in 2008 (21-day) and 87% in 2011 (5-day). When a shock arrives, real
   moves break out of the range more often than promised. The product must say so.

### Where it fails (be honest about these)

- **2009.** After the crash the learned models, trained on only 2006 to 2008, kept
  forecasting crisis-level volatility for too long. HAR was 77% worse than GARCH that year
  at 5 days and about 200% worse at 21 days. The blend was 16% and 68% worse.
- **ETFs.** The edge is mostly in single stocks. For ETFs at 21 days the blend is only 1.6%
  better than GARCH, which is not significant, and LightGBM alone is 18% worse.
- **Sudden shocks** (2008, 2011, 2018, 2020) are not predicted by any model. The models
  react after volatility rises. They do not see it coming.

## Known limits of the data

- **Survivorship bias, only partly fixed.** We use point-in-time index membership, but the
  free price source has no data for about 290 delisted companies (Lehman, Bear Stearns and
  so on). We have prices for 61% of actual index members in 2008, 87% in 2020 and 98% in
  2026. Missing names are disproportionately the ones that blew up, so early-year results
  look somewhat calmer than reality. Fixing this needs a paid data feed.
- **Free data quality.** Yahoo Finance is unofficial, and its terms do not cover commercial
  use. A licensed feed is needed before launch. A stale-price filter removes "zombie"
  tickers (old symbols reused by thinly traded shells).
- **Target is noisy.** "Realized volatility" is built from daily closes. Over 5 days that is
  a rough measurement, which caps how good any score can look.
- **One look at the results has already happened.** The first run exposed a data bug in the
  linear model, which we fixed with the stale-price filter. That was a data-cleaning fix,
  not parameter tuning, but every extra look at test results is a small overfitting risk.
  Future model changes should be judged on new data as it arrives (the public scorecard).

## Data sources

- Prices: Yahoo Finance via `yfinance` (split and dividend adjusted).
- Index membership history: `fja05680/sp500` on GitHub (MIT licence).
- Company names and sectors: Wikipedia, "List of S&P 500 companies".
