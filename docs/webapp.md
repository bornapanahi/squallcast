# The web app (step 5)

Accounts, portfolios, portfolio risk scores, plain-English explanations and a public market risk page.
Code: `tremor/webapp/`. Pages: `tremor/templates/webapp/`. Tests: `tests/test_webapp.py`.

## Run it on your computer

```bash
pip install -r requirements.txt
python -m tremor.ingest                 # prices (about 5 minutes the first time)
python -m tremor.webapp.riskmodel       # correlations and latest prices -> data/riskmodel.npz
python -m tremor.site                   # the public pages: home, scorecard, about, privacy
TREMOR_DEV=1 TREMOR_SIGNUP=open uvicorn tremor.webapp.server:app --port 8000
```

Open http://localhost:8000/market/ and http://localhost:8000/account/signup/. The same server also
answers the home page, the scorecard and the waitlist form (`tremor/web.py`), so one process runs
the whole product. The app needs a forecast
ledger at `data/ledger.sqlite` (restore one with `python -m tremor.backup restore`).

`TREMOR_DEV=1` is for your own computer only: it lets sign-in cookies work without HTTPS.

## What each file does

| File | Job |
| --- | --- |
| `risk.py` | The maths: portfolio risk from holdings' forecasts and correlations, and the 0 to 100 score |
| `riskmodel.py` | Builds the correlation matrix from the last year of prices (run by the daily job) |
| `validate.py` | Backtest of the portfolio method on random portfolios |
| `service.py` | Reads forecasts from the ledger, saves portfolios, history and change notices |
| `explain.py` | Turns numbers into plain-English sentences |
| `security.py` | Password hashing, sign-in sessions, CSRF checks, rate limits |
| `store.py` | Database tables (accounts, portfolios, holdings, history, notices) |
| `views.py`, `server.py` | The pages and the web server |
| `settings.py` | Limits and deployment settings |
| `admin.py` | Command-line tasks: list users, refresh all portfolios |

## How portfolio risk is calculated

Each holding has a forecast sigma (the expected size of its move) in the ledger. A weighted average
of those would assume every holding moves in lockstep. Instead we use the standard formula

    variance = sum over pairs (i, j) of weight_i * weight_j * sigma_i * sigma_j * correlation_ij

with correlations measured from the last 252 trading days and pulled 20% towards the average
(shrinkage). The page shows the estimate next to the "everything moves together" figure, plus each
holding's share of the risk.

### Was it tested?

Yes, in a walk-forward backtest (`python -m tremor.webapp.validate`, results in
`reports/portfolio_validation.txt`). On each non-overlapping test date from 2008 to 2026 it builds 120
random portfolios using only data known that day, then checks what happened next.

| Way of combining | 1 week: inside 90% range | 1 week: real vs estimated variance | 1 month: inside 90% range | 1 month: real vs estimated variance |
| --- | --- | --- | --- | --- |
| Ours (correlation, 20% shrinkage) | 90.6% | 1.07x | 91.8% | 0.97x |
| Weighted average (correlation 1) | 97.4% | 0.55x | 98.2% | 0.50x |
| Ignore correlation (correlation 0) | 67.2% | 3.06x | 67.2% | 2.79x |

So the weighted average overstates swings about twofold, ignoring correlation understates them
about threefold, and the correlation method lands close to target.

### What is weak or unproven

- **No live record.** The portfolio figure is backtested only. The scorecard scores single tickers, not portfolios.
- **Random portfolios are not real ones.** Real portfolios are more concentrated (for example five tech
  stocks). The test does not cover that case specifically.
- **Bad years.** Coverage fell to 82.6% in 2022 (1 week) and 79.2% in 2008 (1 month). Ranges are too
  narrow in crises, when correlations jump.
- **Shrinkage is not proven useful.** 0%, 20% and 40% gave nearly identical results. It is kept as a precaution.
- **The range width is borrowed** from single-ticker calibration. It happened to work for portfolios in the backtest.
- **Selection effects.** The test only draws tickers with complete prices over the following window, and
  the price data lacks many delisted companies. Both flatter the results somewhat.
- **The score scale and the notice threshold (20%) are judgement calls**, not tuned on data.
- **Simplifications:** fixed weights over the window, zero expected return, cash never moves, no
  options, shorts, leverage or uncovered tickers.

## Importing holdings

`/app/portfolios/<id>/import/` (code in `importer.py`, tests in `tests/test_import.py`) adds many holdings at
once from a broker's positions CSV or a pasted list. No broker linking and no outside service.

- **Tables:** finds the header row (anywhere in the first 40 lines) by its symbol column plus a share count,
  market value or percent column, so Fidelity, Schwab, Vanguard and E*TRADE style exports work. Titles, totals,
  pending activity and disclaimers are skipped; a trades table below the positions ends the read; a repeated
  header (one section per account) is followed. The same ticker in several accounts is added up.
- **Lists:** one holding per line, `AAPL 10`, `MSFT $2,500`, `SPY 40%`. Plain numbers are shares unless the
  user picks dollars.
- Shares are preferred over value, and value over percent. Percent-only lists become dollars out of a total
  (default $10,000; only proportions affect risk). Money market sweep funds count as cash.
- Options, shorts, negative amounts and unreadable lines are listed by line number; uncovered tickers are shown
  and left out. Nothing is saved until the user confirms; the confirm step re-checks every row and the
  50-holding limit, all or nothing. The uploaded file is never stored (limit 256 KB; Excel and PDF are refused
  with instructions).

## Limits

The site is free and there are no tiers. Fixed limits live in one place, `settings.LIMITS`: 5 portfolios
per account and 50 holdings per portfolio. Everyone gets the same forecasts and formula, refreshed after
every daily run, with ranges, history and change notices. There is no payment code.

Change notices appear inside the app only. Email delivery needs the mailer from the waitlist work.

## Security

| Protection | How |
| --- | --- |
| Passwords | Argon2id hashes; minimum 10 characters; never logged or stored |
| Sessions | Random token in an HttpOnly, Secure, SameSite=Lax cookie; only its hash is stored; 14 days idle, 60 days maximum |
| CSRF | Hidden token on every form, plus an Origin check |
| Rate limits | 5 failed sign-ins per email and 20 per address per 15 minutes; 5 sign-ups per address per hour |
| Access control | Every portfolio query is filtered by the signed-in user |
| Browser headers | Content-Security-Policy (no inline scripts, no third-party code), no framing, HSTS, no caching of private pages |
| Secrets | None in the repository. The app needs no secret key; the invite code comes from the environment |

Known gaps, to fix before a public launch:

- **No email verification and no password reset.** Both need outgoing email (the mailer is in the
  waitlist pull request). Until then sign-up is invite-only by default.
- **Sign-up reveals whether an email already has an account.** Fixing this also needs email.
- **The per-email sign-in limit lets someone lock a known email out for 15 minutes.**
- **No request size limit.** Put the app behind a reverse proxy (Caddy, nginx or the host's own) that
  limits body size and provides HTTPS.
- **No independent security review** has been done.

## Settings (environment variables)

| Variable | Meaning | Default |
| --- | --- | --- |
| `TREMOR_SITE_NAME` | Product name, used everywhere | `Squallcast` |
| `TREMOR_SIGNUP` | `open`, `invite` or `closed` | `invite` |
| `TREMOR_INVITE_CODE` | The invite code (keep it out of the repo) | empty, which closes sign-up |
| `TREMOR_APP_DB_URL` | Accounts database | `sqlite:///data/app.sqlite` |
| `TREMOR_RISK_MODEL` | Correlation file | `data/riskmodel.npz` |
| `TREMOR_LEDGER` | Forecast ledger | `data/ledger.sqlite` |
| `TREMOR_DEV` | `1` on your own computer only | `0` |
| `TREMOR_TRUST_PROXY` | `1` only behind your own reverse proxy | `0` |

## Postgres

Accounts and the waitlist run on SQLite on your computer and on Postgres (Neon) in production: set
`TREMOR_APP_DB_URL` and `TREMOR_WAITLIST_DB_URL` to the connection string, pasted as the host prints it.
`tests/test_postgres.py` runs sign-up, portfolios, the waitlist and a backup restore against a real
Postgres when `TREMOR_TEST_DATABASE_URL` is set. Copy rows between databases with the backup and
`python -m tremor.publish restore-db`. Add Alembic before changing table layouts once there are real
users. The forecast ledger stays in SQLite (it is a single-writer, append-only file).

## Deployment

See [hosting.md](hosting.md). The daily job sends the ledger, `riskmodel.npz` and the built pages to
the server, which then refreshes every portfolio (so history builds up and notices are raised even
when nobody signs in). `data/app.sqlite` is the only file with personal data; it is backed up daily
(an encrypted copy on GitHub every weekday evening). In production, accounts are in Postgres (Neon).
