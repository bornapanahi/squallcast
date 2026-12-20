# Squallcast: risk forecasting engine

Squallcast is the product name (chosen Dec 2026). The code package and the `TREMOR_*` settings keep
the original working name, "tremor", so nothing breaks. The public name is one setting,
`TREMOR_SITE_NAME`, which defaults to Squallcast.

Forecasts **how much** prices are likely to move (volatility), not **which way**.
No buy or sell signals. Outputs are statistical estimates, not advice.

This repo covers the data pipeline, baseline models, walk-forward backtest, the daily forecast job
with its public, timestamped scorecard, and the landing page with its email waitlist.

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
| `tremor/sources.py` | Swappable price feed (Yahoo today, a licensed feed before launch) |
| `tremor/live.py` | Today's forecasts, made exactly the way the backtest made them |
| `tremor/ledger.py` | Append-only, hash-chained log of every live forecast and outcome |
| `tremor/scoring.py` | Scores forecasts once their 5 or 21 trading days have passed |
| `tremor/scorecard.py` | Scorecard numbers and plain-English verdicts |
| `tremor/site.py`, `tremor/templates/` | Builds the public scorecard pages (static HTML) |
| `tremor/daily.py` | The daily job: top up prices, score, forecast, rebuild the site |
| `tremor/backup.py` | Restores and backs up the ledger (GitHub release assets) |
| `tremor/price_backup.py` | Restores and backs up the price database, so delisted companies are kept |
| `tests/test_live_scorecard.py` | Ledger, scoring, live-equals-backtest and site tests |
| `tremor/waitlist.py` | Email waitlist: double opt-in, consent record, one-click unsubscribe |
| `tremor/mailer.py` | Sends email over SMTP (or saves it to `data/outbox/` when SMTP isn't set) |
| `tremor/web.py` | Small web server: serves the built site and handles the waitlist form |
| `tests/test_waitlist.py` | Waitlist, unsubscribe and landing page tests |
| `tremor/publish.py` | Sends each day's ledger, risk model and pages to the live server; backs up accounts |
| `Dockerfile`, `render.yaml`, `deploy/` | The live server on Render (setup: `docs/hosting.md`) |
| `tests/test_publish.py`, `tests/test_postgres.py` | Publishing, backup and Postgres tests |
| `tremor/seo.py`, `tests/test_seo.py` | Google and Bing ownership checks, live-site search checkup |
| `tools/tiingo_coverage.py` | Checks whether Tiingo has prices for companies Yahoo is missing |

## Hosting

The site runs for $0 with no card on file: Render's free web service (redeploys on every push to
main), Neon's free Postgres for accounts and the waitlist, and a free UptimeRobot ping that keeps it
awake. The daily job sends its results to the server each evening. Setup, limits, backups and
restore: [`docs/hosting.md`](docs/hosting.md). Once it's live, connect Google Search Console and
Bing Webmaster Tools: [`docs/search-console.md`](docs/search-console.md).

## Daily job and public scorecard (step 4)

```bash
python -m tremor.daily                 # after the US close: prices, scoring, forecasts, site
python -m tremor.daily --skip-ingest   # same, with prices already in the database
python -m tremor.daily --verify        # check the ledger's hash chain
python -m tremor.site                  # rebuild the pages only
python -m http.server -d site_build    # preview at http://localhost:8000/scorecard/
```

It runs automatically every weekday evening in GitHub Actions (`.github/workflows/daily.yml`):
at 6:30 PM New York time (7:30 PM in summer; schedules run in UTC), with retries at 7:45 PM and
10:30 PM that do nothing if the evening's
forecasts are already logged. It can also be started by hand from the Actions tab ("Run workflow").
GitHub emails the repository owner when a run fails. Missed days are never filled in later.

To run it on your own machine instead, always restore the ledger first and back it up after:

```bash
python -m tremor.backup restore      # newest backup -> data/ledger.sqlite
python -m tremor.daily
python -m tremor.backup upload       # checks nothing was lost, then uploads a new copy
```

**What gets logged.** For every stock and ETF in the universe on the latest closed trading day,
and for 5 and 21 trading days ahead: the headline blend, GARCH, the naive 21-day baseline and the
two learned models on their own, each with its 90% range. That is about 5,400 rows a day.

**Why the record can be trusted.**
- *Written before the outcome exists.* Each run stores its UTC write time and a deadline: the next
  market open (holidays ignored, which only makes the deadline stricter). Late runs are kept but
  excluded from the scorecard. The job refuses to use a session that has not closed yet, because a
  feed queried during market hours returns a partial bar.
- *Append-only.* SQLite triggers reject every UPDATE and DELETE. Corrections go in a public notes table.
- *Tamper-evident.* Each run stores a SHA-256 hash of its forecasts chained to the previous run.
  `--verify` recomputes it, and the CSV downloads let anyone else do the same. For a timestamp that
  does not depend on our own clock, publish each day's run hash somewhere public (a git commit, a post).
- *Same method as the backtest.* Same code, same refit schedule, same range calibration. A test checks
  that a live forecast equals the backtest's forecast for that day, to six digits.
- *Scored only when complete.* An outcome is recorded once the close of day t+h exists. Missing prices
  (delistings) are recorded as `no_data` and counted, not dropped.
- *Versioned.* `METHOD_VERSION` in `live.py` must be bumped when the method changes; the scorecard
  then starts the new version's record from zero.

**The ledger file (`data/ledger.sqlite`) cannot be rebuilt.** The price database can be downloaded
again; the ledger cannot. Every run that changes it uploads a new compressed copy to the private
`ledger-backups` release of this repository (`tremor/backup.py`). Copies are never overwritten. All
copies from the last 30 days are kept, plus one per month forever. Before uploading, the job checks
the hash chain and that the new ledger still contains every earlier run, so a broken run cannot
replace a good backup. Each Actions run also keeps its own copy for 90 days. The ledger holds no
secrets (its forecasts are published on the scorecard as CSV; realised outcomes are not), so the
backups are not encrypted.

**The price database is backed up too.** The free price feed drops a company's history soon after
it leaves the market, so a fresh download is not the same as the database we have. About once a week
the job uploads a compressed copy to the private `price-backups` release (`tremor/price_backup.py`),
keeping the newest four. If the Actions cache is lost, the newest copy is restored instead of
re-downloading. An upload is refused if any company or any day of prices would be lost compared with
the last copy.

**Pages** (clean URLs, a title, description and canonical link each, plus sitemap.xml and robots.txt):
`/scorecard/`, `/scorecard/methodology/`, `/scorecard/backtest/`, `/scorecard/log/` and one page per
day (`/scorecard/log/2026-12-14/`, marked noindex because they are mostly tables). Raw data is at
`/scorecard/data/forecasts.csv` and `runs.csv`. The public CSV leaves out realised returns,
realised variance and QLIKE (they are close to raw price data, which Yahoo's terms don't let us
redistribute); those stay in the private ledger, which the scoring reads. Set `TREMOR_SITE_URL` and `TREMOR_SITE_NAME` once
the name and domain are chosen. Verdicts stay at "too early to judge" until 60 trading days are scored.

**Swapping the data feed.** Write a `PriceSource` subclass in `tremor/sources.py`, register it, and set
`TREMOR_PRICE_SOURCE`. Each run records which source it used.

## Landing page and waitlist (step 6)

```bash
python -m tremor.site                        # builds /, /about/, /privacy/ and the scorecard
TREMOR_DEV=1 uvicorn tremor.webapp.server:app --port 8000   # the whole site at http://localhost:8000/
python -m tremor.waitlist stats              # pending and confirmed signups
python -m tremor.waitlist export list.csv    # confirmed addresses with their unsubscribe links
```

**One server.** `tremor.webapp.server:app` serves everything: the static pages, the waitlist routes
in `tremor/web.py` and the signed-in app. Every public page has a Sign in link in its header.

**Pages.** `/` (what the product does, the signup form, a link to the scorecard), `/about/` (who
builds it and how it's tested) and `/privacy/`. Each has its own title, description, canonical link
and structured data (`Organization` and `WebSite` on the home page, `BreadcrumbList` on the others).
They are static HTML like the scorecard, so they load fast and search engines read them directly.

**Signups.** Stored in `data/waitlist.sqlite` (its own file). The flow is double opt-in: the visitor
ticks an unticked consent box, gets one email with a confirmation link, and only counts once they
click it. Each signup stores the exact consent wording and its version. Unconfirmed signups are
deleted after 14 days. Unsubscribing (a link in every email, plus the `List-Unsubscribe` header that
gives Gmail and Apple Mail their one-click button) deletes the address. The form gives the same
answer whether or not an address is already on the list, ignores bots that fill a hidden field, and
allows 5 signups per IP per hour. If the server sits behind a proxy or CDN, run uvicorn with
`--proxy-headers` so that limit sees real visitor IPs.

**Settings** (environment variables):

| Variable | What it is |
|---|---|
| `TREMOR_SITE_NAME`, `TREMOR_SITE_URL` | Product name and domain, used everywhere including emails |
| `TREMOR_FOUNDER_NAME` | Name on the About page |
| `TREMOR_CONTACT_EMAIL` | Public contact address (About, Privacy, footer); set to an empty value to hide it |
| `TREMOR_SMTP_HOST`, `TREMOR_SMTP_PORT`, `TREMOR_SMTP_USER`, `TREMOR_SMTP_PASSWORD` | Any SMTP email provider |
| `TREMOR_MAIL_FROM` | Sender, e.g. `Squallcast <hello@squallcast.com>` (must be on a domain verified with the provider) |
| `TREMOR_WAITLIST_DB` | Where signups are stored |

Without `TREMOR_SMTP_HOST` nothing is sent: emails are saved as `.eml` files in `data/outbox/`,
which is enough to test the whole flow locally.

**Sending with Resend** (the chosen provider; free plan: 3,000 emails a month, 100 a day):
1. Create an account at resend.com and add the site's domain. Add the DNS records it shows
   (SPF and DKIM) at the domain registrar, and wait until Resend marks the domain verified.
2. Create an API key with "sending access" only.
3. Set `TREMOR_SMTP_HOST=smtp.resend.com`, `TREMOR_SMTP_PORT=587`, `TREMOR_SMTP_USER=resend`,
   `TREMOR_SMTP_PASSWORD=<the API key>` and `TREMOR_MAIL_FROM="Name <hello@yourdomain.com>"`.
   Keep the key out of git; set it as an environment variable on the server.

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
  free price source is missing prices for 373 former and current members since 2005 (365
  index stints with no prices at all: Bear Stearns, Merrill Lynch, Wachovia and so on; the
  list is in `tools/coverage/missing_on_yahoo.csv`). We have prices for 61% of actual index members in 2008, 87% in 2020 and 98% in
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

## Checking Tiingo coverage of the missing companies

Tiingo is the paid feed we are considering. Before paying, this checks whether it has prices
for the companies Yahoo is missing, using Tiingo's free account.

1. Create a free account at tiingo.com and copy your API token from the account's "API" page.
2. Put the token in an environment variable for the current terminal window only. It is
   never saved in the repository; do not paste it into any file here.
   - Mac or Linux: `export TIINGO_API_KEY=your_token_here`
   - Windows PowerShell: `$env:TIINGO_API_KEY="your_token_here"`
3. Run from the repository folder:

```bash
python tools/tiingo_coverage.py --catalogue-only    # quick: Tiingo's public symbol list, no key used
python tools/tiingo_coverage.py --max-requests 45   # about 1 hour: a sample spread across the years
python tools/tiingo_coverage.py                     # everything: about 8 hours, leave it overnight
```

The free account allows 50 requests an hour, so the script waits 75 seconds between tickers.
Answers are cached in `data/tiingo_cache/`, so it can be stopped with Ctrl+C and re-run to
continue. The result goes to `reports/tiingo_coverage.txt` (counts only, no Tiingo prices):
how many missing stints Tiingo fills, and the estimated share of index members with prices
in each year once Tiingo is added. `tools/build_missing_list.py` rebuilds the list of missing
companies from Yahoo (`tools/coverage/`).

The free account is for personal, internal use only. Its data must not be shown on the site.

## Data sources

- Prices: Yahoo Finance via `yfinance` (split and dividend adjusted).
- Index membership history: `fja05680/sp500` on GitHub (MIT licence).
- Company names and sectors: Wikipedia, "List of S&P 500 companies".
