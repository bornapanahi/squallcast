# Putting the site online for $0

Checked December 2026. Free plans change, so re-check them once a year.

## The short version

| Piece | Service | Cost | Card needed |
|---|---|---|---|
| Web server (all pages, waitlist, app) | Render, free web service | $0 | No |
| Accounts and waitlist database | Neon, free Postgres | $0 | No |
| Keep-awake ping every 5 minutes | UptimeRobot, free plan | $0 | No |
| Daily forecasts, page builds, backups | GitHub Actions (already running) | $0 | No |

**Nothing here can charge you.** With no card on file, Render suspends the site instead of
billing, and Neon blocks extra use instead of billing. UptimeRobot's free plan has no paid
usage at all.

The address will be `https://squallcast.onrender.com`, or another name if that one is taken.

## How it fits together

- **Render** runs the Docker image from this repository and redeploys on every push to main.
  Its free plan has **no lasting disk**: every restart or deploy starts from an empty folder.
- **Accounts and the waitlist** live in Neon's Postgres database, so restarts never touch them.
- **The ledger copy, risk model and pages** are rebuilt every evening by the daily job. The job
  also keeps that bundle on the private `live-bundle` release. When the server starts, it downloads
  the newest bundle using a read-only GitHub token, so the site is back within a minute or two of
  any restart. The master ledger stays on the `ledger-backups` release, as before.
- **Every weekday evening** the daily job sends the new bundle straight to the server
  (`/internal/publish`, protected by a secret token). The server checks it, swaps it in and
  refreshes every portfolio. Then the job takes an encrypted copy of the accounts and waitlist
  (`/internal/backup`) and stores it on the private `app-backups` release.

## Keeping it awake

Render's free plan puts a site to sleep after 15 minutes without visitors. Waking it takes
about a minute, and the visitor waits that whole time.

**The fix: UptimeRobot (free, no card, commercial use allowed) visits `/healthz` every
5 minutes**, so the site never goes 15 minutes without traffic. It also emails you if the site goes down.

Does it fit Render's free hours? Render gives **750 free instance hours a month** per account. One
service awake all month uses at most 31 × 24 = **744 hours**, so it fits with 6 hours to spare. That
only holds for **one** free service: a second always-on free service on the same account would run out
around day 16, and Render would then suspend **all** free services until the next month.

Why not a GitHub Actions ping? This repository is private, so Actions minutes count against the free
2,000 a month. Every run is billed as at least one minute, so a ping every 10 minutes would use about
4,460 minutes a month, more than double the allowance. Scheduled runs can also start 10 to 30 minutes
late, which is longer than Render's 15-minute sleep timer. The daily job already uses part of the
allowance too.

What can still go wrong:
- **A restart still costs about a minute.** Deploys, Render maintenance and crashes restart the
  server. It then has to start up and reload the newest bundle from GitHub. The ping can't prevent this.
- **If UptimeRobot misses pings** (an outage on their side), the site can fall asleep. The next visitor
  then waits about a minute.
- **Bandwidth:** with no card on file, going past Render's free outbound bandwidth suspends the site
  for the rest of the month instead of billing. That's far above what this site uses now.
- **Neon sleeps after 5 minutes idle.** This can't be turned off on the free plan, and the ping
  doesn't touch the database. The first sign-in after a quiet spell takes about half a second longer.

## Setup

Follow `go-live-checklist-windows.md`, which has step-by-step Windows commands. The settings it uses:

| Setting (on Render) | Value |
|---|---|
| `TREMOR_SITE_URL` | `https://<service name>.onrender.com` |
| `TREMOR_APP_DB_URL` | Neon connection string (paste it exactly as Neon shows it) |
| `TREMOR_WAITLIST_DB_URL` | the same Neon connection string |
| `TREMOR_PUBLISH_TOKEN` | a long random secret, also saved on GitHub |
| `TREMOR_INVITE_CODE` | the code early users type to sign up |
| `TREMOR_GITHUB_TOKEN` | fine-grained GitHub token: this repository only, Contents read-only |
| `TREMOR_SITE_NAME`, `TREMOR_SIGNUP`, `TREMOR_BUNDLE_REPO` | already set in `render.yaml` |

| Setting (on GitHub, Settings > Secrets and variables > Actions) | Value |
|---|---|
| Secret `TREMOR_PUBLISH_TOKEN` | the same publish token |
| Secret `TREMOR_BACKUP_PASSPHRASE` | a long random passphrase. **If you lose it, the backups can't be opened** |
| Variable `TREMOR_SITE_URL` | the same address as on Render |

After go-live, set up Google Search Console and Bing: `search-console.md` (optional settings
`TREMOR_GOOGLE_VERIFICATION_FILE` on Render, or `TREMOR_GOOGLE_SITE_VERIFICATION` on GitHub).

## Limits of the free setup

- **No email until a domain is bought.** Resend only sends from a domain you own, so waitlist
  confirmations can't go out from `onrender.com`. They're written to the server's outbox folder,
  which is wiped on restart. Keep the waitlist unpromoted and sign-up invite-only until there's a domain.
- **512 MB of memory and a slow shared CPU.** Fine for a few users. Portfolio refreshes slow down as
  users grow.
- **Neon free storage is 1 GB.** That's thousands of accounts. Hitting it blocks new writes; nothing is
  deleted or billed.
- **The GitHub token expires.** Fine-grained tokens can last at most a year. Set a calendar reminder
  to make a new one and paste it into Render.

## Backups and restore

| What | Master copy | Backups |
|---|---|---|
| Forecast ledger | GitHub release `ledger-backups` | unchanged; the server only holds a copy |
| Pages and risk model | rebuilt every evening | the newest 5 bundles on release `live-bundle` |
| Accounts and waitlist | Neon | Neon's own 6-hour restore window, plus an encrypted copy every weekday evening on release `app-backups` (30 days kept, then one a month) |

**Restore the accounts** into a new, empty Neon database:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -in app-YYYYMMDDTHHMMSSZ.tar.gz.enc -out app.tar.gz
TREMOR_APP_DB_URL=<new Neon string> TREMOR_WAITLIST_DB_URL=<same> python -m tremor.publish restore-db app.tar.gz
```

The password it asks for is the backup passphrase. The restore refuses to write over existing rows.
Then put the new connection string on Render.

## Later: domain, email, more capacity

1. **Domain** (about $10 to $15 a year): Render > Settings > Custom Domains, add the DNS records it
   shows, and change `TREMOR_SITE_URL` on Render and GitHub.
2. **Email:** verify the domain in Resend's free plan (3,000 emails a month) and set the
   `TREMOR_SMTP_*` and `TREMOR_MAIL_FROM` variables on Render (README, "Sending with Resend").
3. **More capacity** only if the site outgrows the free plans. That would be the first paid step,
   and only if you decide to take it.

## Sources (checked 2026-12-15)

- [Render free plan](https://render.com/docs/free), [Render Blueprint spec](https://render.com/docs/blueprint-spec)
- [Neon free plan](https://neon.com/docs/introduction/free-plan), [Neon limits and what happens at them](https://neon.com/faqs/free-plan-limits-and-quotas)
- [UptimeRobot free plan terms](https://help.uptimerobot.com/en/articles/11604710-who-should-use-uptimerobot-s-free-plan)
- [GitHub plans (Actions minutes)](https://docs.github.com/en/get-started/learning-about-github/githubs-plans)
- Not chosen: [Fly.io cost management](https://docs.fly.io/about/cost-management) (no spending cap,
  card billed on overage), [Oracle Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm)
  (card check, harder setup, idle servers can be stopped)
