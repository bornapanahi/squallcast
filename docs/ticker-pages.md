# Public ticker pages

One risk page per stock (`/risk/aapl/`) and per ETF (`/etf/spy/`), plus two hub pages
(`/risk/` by sector, `/etf/` by fund group). They are built with the rest of the public
site by `python -m tremor.site`, after each daily run. Code: `tremor/tickerpages.py`,
templates `ticker.html` and `ticker_hub.html`.

## What each page shows

All of it comes from the forecast ledger (plus names and sectors, and the correlation
file when it exists):

- the latest one-week and one-month 90% ranges, the risk score and level;
- whether the estimate is rising or falling (from the 6th and 22nd day of history);
- plain-English sentences built from that ticker's numbers: a $10,000 example, how it
  compares with SPY, with a "last month repeats" estimate, how much the models agree,
  and whether the one-month forecast implies swings picking up or settling;
- where it sits among its sector (or fund group) peers, and the closest peers;
- the tickers it has moved with most over the past year;
- a chart of every past one-week range with the real move once the week ended;
- its own track record against GARCH and the naive baseline, saying "too early to judge"
  until it has the same amount of history the full scorecard waits for.

## Rollout and indexing

| Setting | Where | Default |
| --- | --- | --- |
| Which tickers get a page | `WAVES` in `tremor/tickerpages.py` | wave 1: 50 tickers |
| How many waves are on | env `TREMOR_TICKER_WAVES` | 1 |
| Days of forecasts before a page is indexed | env `TREMOR_TICKER_INDEX_MIN_DAYS` | 20 |

A page with less history is still built, but carries `noindex` and stays out of
`sitemap.xml`. A hub is indexed once at least one page under it is.

To add the next wave once Search Console shows wave 1 indexed (the SEO plan says to
wait 4 to 6 weeks): run `python -m tremor.tickerpages next-wave` where the price
database exists, check the list, paste it into `WAVES` as a new list, and set
`TREMOR_TICKER_WAVES=2`.

## Data licence

Pages show forecasts and scores, never price levels or price series. The chart does show
the real percentage move over each finished one-week window, as the scorecard's daily
log and CSV already do. With a feed whose licence forbids displaying anything derived
from prices, that dot would have to go.
