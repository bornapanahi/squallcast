# Google Search Console and Bing Webmaster Tools: step by step (Windows)

Do this **after** the site is live on Render (see `hosting.md` and the go-live checklist).
It takes about 20 minutes, all in the browser. Everything here is free, and no card is asked for.

## What this does, and what it doesn't

- **Verifying ownership does not move the site up in Google by itself.** It gives you the tools:
  you can hand Google the sitemap, ask it to look at a page now instead of whenever it finds it,
  and see which searches show the site, which pages are indexed and what went wrong.
- Ranking comes from useful pages, other sites linking to yours, and time. For a new site on a
  free `onrender.com` address, expect **weeks before pages show up at all and months before they
  rank for anything competitive**. Nobody can promise a position on Google.
- On purpose, most per-ticker pages stay `noindex` until they have about 20 days of forecasts
  (`ticker-pages.md`). That's expected, not an error.

## Before you start

Open PowerShell in the repo folder and check the live site the way a search engine sees it
(replace the address with yours):

```powershell
python -m tremor.seo check https://squallcast.onrender.com
```

(Use `py` if `python` isn't found.) Every line should say `PASS`. The most likely `FAIL` is the
canonical address: it means the pages were built before the GitHub variable `TREMOR_SITE_URL` was
set. Fix: set it (go-live checklist, step 5), then on GitHub go to **Actions > Daily forecast >
Run workflow**, wait for the green tick, and run the check again.

## 1. Add the site to Google Search Console

1. Go to https://search.google.com/search-console and sign in with your Google account.
2. Click the property menu (top left) > **Add property**.
3. Pick **URL prefix** (the right-hand box), not **Domain**. The Domain type needs DNS settings,
   which only the owner of `onrender.com` has. Type your full address with `https://` and the slash
   at the end, for example `https://squallcast.onrender.com/`, and click **Continue**.

## 2. Prove you own it

Pick **one** of these two methods. **Method A is the easier one**: it only touches Render, and the
server answers within a few minutes.

### Method A (recommended): HTML file

1. In the verification box, open **HTML file**. Google offers a file to download with a name
   like `google1a2b3c4d5e6f7a8b.html`. **You don't need to download it, just copy the file name.**
2. In another tab, open https://dashboard.render.com > the `squallcast` service > **Environment**.
3. Click **Add Environment Variable**:

   | Key | Value |
   |---|---|
   | `TREMOR_GOOGLE_VERIFICATION_FILE` | the file name, for example `google1a2b3c4d5e6f7a8b.html` |

4. Click **Save, rebuild, and deploy**. Wait until the service shows **Live** (a few minutes).
5. Check it in your browser: `https://squallcast.onrender.com/google1a2b3c4d5e6f7a8b.html` should
   show one line, `google-site-verification: google1a2b3c4d5e6f7a8b.html`.
6. Back in Search Console, click **Verify**.

### Method B: HTML tag

1. In the verification box, open **HTML tag** and copy the whole `<meta ...>` line Google shows.
   (Pasting the whole line is fine; the site takes out the code it needs.)
2. On GitHub: **squallcast > Settings > Secrets and variables > Actions > Variables > New repository
   variable**:

   | Name | Value |
   |---|---|
   | `TREMOR_GOOGLE_SITE_VERIFICATION` | the line you copied |

3. Rebuild the pages: **Actions > Daily forecast > Run workflow**. Wait for the green tick (the
   tag is written into the pages when they're built, so this step is needed).
4. Check: open your site, right-click > **View page source**, press Ctrl+F and search for
   `google-site-verification`. Then click **Verify** in Search Console.

**Keep the setting forever.** Google re-checks from time to time; if the file or tag disappears,
the site becomes unverified. If you later buy a domain, add a new property for it and verify it
the same way.

## 3. Submit the sitemap

1. In Search Console, left menu > **Sitemaps**.
2. Under **Add a new sitemap** type `sitemap.xml` and click **Submit**.
3. It may say **Couldn't fetch** for the first hour or so. That's normal for new sites. Check
   again the next day; it should say **Success** and show how many pages it found.

The sitemap lists only pages that are ready to be indexed. It updates by itself every weekday
evening, so you never need to submit it again.

## 4. Ask Google to look at the key pages now

Google allows only a small number of these requests per day, so use them on the pages that matter.
For each address below: paste it in the search bar at the top of Search Console, wait for the
result, then click **Request indexing**. It can take a minute per page.

1. `https://squallcast.onrender.com/` (home)
2. `https://squallcast.onrender.com/scorecard/`
3. `https://squallcast.onrender.com/market/`
4. `https://squallcast.onrender.com/about/`
5. `https://squallcast.onrender.com/scorecard/methodology/`
6. `https://squallcast.onrender.com/recap/` (once the first weekly recap is out)

"URL is not on Google" on day one is normal. Requesting indexing puts the page in a queue; it
doesn't guarantee it gets indexed. Don't request the same page again and again, it doesn't help.

## 5. Bing (also powers DuckDuckGo and Yahoo results)

1. Go to https://www.bing.com/webmasters and sign in (a Microsoft or Google account both work).
2. Choose **Import your sites from GSC** and click **Import**, then allow access.
3. Tick your site and click **Import**. Bing copies the verification and the sitemap, so there's
   nothing to set on Render or GitHub.

If the import doesn't work, use **Add your site manually** > **HTML Meta Tag**, put the code in a
GitHub Actions variable named `TREMOR_BING_SITE_VERIFICATION`, and run the Daily forecast workflow
(same as Method B above).

## 6. What to look at afterwards (once a week is plenty)

- **Pages** (left menu, under Indexing): how many pages are indexed and why others aren't.
  "Excluded by 'noindex' tag" is expected for young ticker pages and for log days.
- **Performance**: which searches show the site and how often people click. Data starts a few
  days after verification and is thin for the first weeks.
- **Experience > Core Web Vitals**: page speed as Chrome users see it. Needs real traffic first.
- When Search Console shows new ticker pages getting impressions, that's the signal to add the
  next wave (`ticker-pages.md`).

## Things that help ranking over time (honest list)

- Keep the daily job running: fresh, dated pages and a growing public track record.
- Publish the weekly recap on its fixed day.
- Earn links from real places (a Show HN post, useful Reddit answers, blogs that cite the scorecard).
- Keep UptimeRobot pinging `/healthz`; a sleeping free server makes Google's first visit slow.
- A custom domain later helps people remember and link to the site. It isn't required to rank.

## Settings reference

| Setting | Where | What it does |
|---|---|---|
| `TREMOR_GOOGLE_VERIFICATION_FILE` | Render > Environment | the server answers `/<that name>` for Google's HTML-file check |
| `TREMOR_GOOGLE_SITE_VERIFICATION` | GitHub Actions variable | `google-site-verification` meta tag on every page |
| `TREMOR_BING_SITE_VERIFICATION` | GitHub Actions variable | `msvalidate.01` meta tag on every page (only if the Bing import fails) |
| `TREMOR_SITE_URL` | Render **and** GitHub | the address used in canonical links, the sitemap, robots.txt and structured data |

Meta tags can also be set on Render; then they appear on the pages the server draws itself
(`/market/`, sign-in), but not on the home page, which is built on GitHub.

Sources (checked 2026-12-16): [Google: verify your site ownership](https://support.google.com/webmasters/answer/9008080),
[Bing: import sites from Search Console](https://blogs.bing.com/webmaster/september-2019/Import-sites-from-Search-Console-to-Bing-Webmaster-Tools).
