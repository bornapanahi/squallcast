# Putting the site online

Checked December 2026. Free tiers change often, so re-check prices before relying on them.

## The short version

- **Now (launch): Fly.io, Free plan.** One small always-on server with a 1 GB disk at
  `https://squallcast.fly.dev`. Expected cost **$0 a month** (about $4.55 of usage, inside the
  plan's $5 monthly allowance). Needs a payment card on file.
- **Later (real users, a domain, payments):** stay on Fly and move up to paid usage
  (about $10 to $15 a month with a bigger server and Postgres), adding a custom domain, Resend
  email and a managed Postgres database for accounts.

## Why Fly.io

What the site needs, and how the options compare:

| Need | Fly.io Free plan | Render free | Railway free | Koyeb free | PythonAnywhere free | Oracle Always Free | Small VPS (Hetzner) |
|---|---|---|---|---|---|---|---|
| Disk that survives restarts (ledger, accounts) | Yes, volumes up to 5 GB | **No** | 0.5 GB | **No** | Yes | Yes | Yes |
| Never sleeps (forms always work) | Yes | **No**, sleeps after 15 min | Sleeps when idle | **No**, sleeps after 1 h | Yes | Yes | Yes |
| HTTPS on a free subdomain | Yes (`*.fly.dev`) | Yes | Yes | Yes | Yes | **No**, you set it up | **No**, you set it up |
| Receives the daily results | Yes (via our upload route) | n/a | Yes | n/a | Limited (outbound allowlist; scheduled tasks no longer free) | Yes | Yes |
| Server upkeep (security updates, firewall) | None | None | None | None | None | **All yours** | **All yours** |
| Monthly cost | $0 expected | $0 | $0 | Free plan closed to new accounts | $0 | $0 | about $7 to $8 (EU), much more in US |

Render and Koyeb would lose the ledger and every account on each restart. Oracle's free
server is genuinely free, but in 2026 it was cut to half its old size, idle machines can be
reclaimed, and you would run the operating system yourself. That is a lot of upkeep for a first
deploy. Railway's Hobby plan ($5 a month) is the closest alternative to Fly if Fly ever stops
working out.

## What it costs

| Item | Price | Our use | Per month |
|---|---|---|---|
| Server: shared-cpu-1x, 512 MB | $4.39 a month if always on | 1 | $4.39 |
| Disk (volume) | $0.15 per GB | 1 GB | $0.15 |
| Daily disk snapshots | first 10 GB free | a few MB each | $0 |
| Traffic out of Fly | $0.02 per GB | well under 10 GB at first | ~$0 |
| Shared IPv4 and IPv6 | free | | $0 |
| **Total** | | | **~$4.55, covered by the $5 allowance** |

Things to know:
- Without a card the plan gives a one-time $1 and stops machines after 5 minutes, so a card is needed.
- If usage ever passes $5 in a month, the whole month is billed at normal rates (about $5 to $6 at our
  size). Fly emails when $1 or less of the allowance is left. Don't buy a dedicated IPv4 ($2 a month)
  or add a second machine.
- The server answers about 130 MB of memory when idle. 512 MB plus 512 MB of swap leaves room for
  the nightly update.

## One-time setup (about 30 minutes)

You need: the repository on your computer, a terminal, and Python 3.

### 1. Make a Fly account and install its tool

1. Sign up at [fly.io](https://fly.io/app/sign-up) and add a payment card under Billing.
2. Install `flyctl`:
   - Mac: `brew install flyctl`
   - Linux: `curl -L https://fly.io/install.sh | sh`
   - Windows (PowerShell): `pwsh -Command "iwr https://fly.io/install.ps1 -useb | iex"`
3. Log in: `fly auth login`

### 2. Create the app and its disk

In the repository folder:

```bash
fly apps create squallcast            # if the name is taken, pick another (see below)
fly volumes create data --region iad --size 1
```

Answer **yes** to the warning about a single volume. One server with one disk is what we want:
the ledger and accounts are SQLite files, which must have exactly one server writing them.

If you picked another app name, change `app = "squallcast"` and `TREMOR_SITE_URL` in `fly.toml`
to match (the address is always `https://<app name>.fly.dev`).

### 3. Make the secrets

Run this three times and keep each result in a password manager:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

- **Publish token**: lets the daily job send results to the server.
- **Backup passphrase**: encrypts account backups. **If you lose it, the backups can't be opened.**
- **Invite code**: what your father (and other early users) type to create an account.

Give the server its two secrets:

```bash
fly secrets set TREMOR_PUBLISH_TOKEN=<publish token> TREMOR_INVITE_CODE=<invite code>
```

### 4. First deploy

```bash
fly deploy --ha=false
fly status          # should list exactly ONE machine
```

If `fly status` shows two machines, run `fly scale count 1` (two servers would each get their own,
different copy of the accounts). Then open `https://squallcast.fly.dev/healthz`: it should say `ok`.
The home page says "being set up" until step 6.

### 5. Connect GitHub to the server

On GitHub: repository > Settings > Secrets and variables > Actions.

| Kind | Name | Value |
|---|---|---|
| Secret | `FLY_API_TOKEN` | output of `fly tokens create deploy -x 8760h` (valid one year; renew yearly) |
| Secret | `TREMOR_PUBLISH_TOKEN` | the publish token from step 3 |
| Secret | `TREMOR_BACKUP_PASSPHRASE` | the backup passphrase from step 3 |
| Variable | `TREMOR_SITE_URL` | `https://squallcast.fly.dev` |

### 6. Put the pages up

GitHub > Actions > **Publish to live site** > Run workflow. It takes the newest daily run's results
and sends them. After it finishes, `https://squallcast.fly.dev/` shows the home page and scorecard.

From then on everything is automatic:
- **Every weekday evening** the daily job sends the new ledger, risk model and pages, the server
  refreshes every portfolio, and an encrypted copy of the accounts and waitlist goes to the private
  `app-backups` release.
- **Every change merged to main** is tested and deployed by the **Deploy** workflow. Each deploy
  restarts the one server, so the site is down for roughly 10 to 30 seconds.

## Settings on the server

Already set in `fly.toml` or the Dockerfile: `TREMOR_SITE_NAME`, `TREMOR_SITE_URL`,
`TREMOR_SIGNUP=invite`, `TREMOR_SITE_DIR=/data/site`, `TREMOR_TRUST_PROXY=1` (Fly's proxy adds the
visitor's address last in `X-Forwarded-For`, which the rate limits use).

Set as secrets with `fly secrets set NAME=value` (never in the repository):

| Variable | When |
|---|---|
| `TREMOR_PUBLISH_TOKEN` | now |
| `TREMOR_INVITE_CODE` | now |
| `TREMOR_CONTACT_EMAIL` | when you want a contact address on the privacy page |
| `TREMOR_SMTP_HOST`, `TREMOR_SMTP_PORT`, `TREMOR_SMTP_USER`, `TREMOR_SMTP_PASSWORD`, `TREMOR_MAIL_FROM` | once a domain is bought and verified with Resend (README, "Sending with Resend") |
| `TREMOR_APP_DB_URL` | when accounts move to Postgres |

All files live on the disk at `/data`: `app.sqlite` (accounts), `waitlist.sqlite`,
`ledger.sqlite` (the server's copy), `riskmodel.npz`, `site/` (the pages) and `outbox/`.

## Limits of the free launch setup

- **No email yet.** Resend only sends from a domain you own, so waitlist confirmations can't go out
  from `fly.dev`. Until there is a domain, they are saved on the server in `/data/outbox/` instead of
  sent. Keep the waitlist form unpromoted until then, and keep sign-up invite-only (there is no
  password reset or email verification without email).
- **One server.** If Fly's machine or host has a problem, the site is down until it recovers.
  Fine for a first user; not for paying customers.
- **A `fly.dev` address** looks less trustworthy than your own domain and builds no search ranking
  you can keep. The scorecard's history is safe either way: it lives in the GitHub backups.

## Backups and how to restore

| What | Where the master copy is | Backups |
|---|---|---|
| Forecast ledger | GitHub release `ledger-backups` (unchanged) | the server only holds a copy; any publish restores it |
| Pages, risk model | rebuilt by every daily run | re-run **Publish to live site** |
| Accounts and waitlist | the server disk | Fly daily snapshots, 30 kept; encrypted copy on release `app-backups` each weekday evening |

**Undo a bad day on the disk** (Fly snapshot):

```bash
fly volumes list                        # note the volume id (vol_...)
fly volumes snapshots list <vol id>     # pick a snapshot from before the problem
fly volumes create data --snapshot-id <snapshot id> --region iad --size 1
fly machine destroy <machine id> --force   # from fly status
fly deploy --ha=false                   # the new machine attaches the restored disk
```

Then delete the old volume with `fly volumes destroy <old vol id>` once the site looks right.

**Restore from the encrypted GitHub copy** (if Fly itself is lost):

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -in app-YYYYMMDDTHHMMSSZ.tar.gz.enc -out app.tar.gz
tar xzf app.tar.gz                      # app.sqlite and waitlist.sqlite
fly ssh sftp shell                      # then: put app.sqlite /data/app.sqlite (and the waitlist file)
fly machine restart <machine id>
```

The password asked for is the backup passphrase.

## Risks

- **Bill surprise:** small. Usage sits near $4.55 of a $5 allowance; going over costs about $5 to $6
  for that month. Check Billing in the Fly dashboard after the first month.
- **Free plan rules change:** Fly ended a free tier once before (2024) and brought one back in
  November 2026. If it goes again, the setup still runs on Pay As You Go for about $4.55 a month, or
  moves to Railway Hobby or a small VPS with the same Dockerfile.
- **Personal data:** account emails and password hashes live on Fly's disk and, encrypted, in the
  GitHub release. Lose the backup passphrase and those copies are useless; leak it and they are
  readable. Keep it only in a password manager.
- **Publish token leak:** someone could send a fake bundle. The server still refuses any ledger that
  drops history or fails its hash chain, but they could replace the pages. Rotate it with
  `fly secrets set` and the GitHub secret if in doubt.
- **Disk growth:** the ledger and the scorecard's CSV grow by roughly 0.5 to 1 MB each per trading
  day. 1 GB lasts well over a year; grow it with `fly volumes extend <vol id> --size 2` ($0.15 per GB).
- **Data licence:** the price feed is still Yahoo Finance, which does not allow commercial use. Fine
  for a free preview, not for a paid launch.

## Later: domain, email and Postgres

When there are real users or before charging:

1. **Domain** (about $10 to $15 a year for a .com): buy it, then `fly certs add yourdomain.com` and
   add the DNS records it shows. Set `TREMOR_SITE_URL` in `fly.toml` and the GitHub variable to the
   new address. Fly keeps `fly.dev` working too.
2. **Email:** verify the domain in Resend (free: 3,000 emails a month, 100 a day) and set the
   `TREMOR_SMTP_*` and `TREMOR_MAIL_FROM` secrets. This unlocks waitlist confirmations, then
   password reset and email verification.
3. **Bigger server:** `fly scale memory 1024` (about $8.78 a month) once portfolio refreshes or traffic grow.
4. **Postgres for accounts:** Fly Managed Postgres (Developer plan, $4 a month) or Neon's free plan
   (1 GB per project, sleeps after 5 minutes idle, which only adds a short delay). Set `TREMOR_APP_DB_URL`
   and copy the rows across (see docs/webapp.md). The forecast ledger stays a SQLite file. The waitlist
   is still SQLite and would need the same move.
5. **Uptime:** a second region needs Postgres first, because SQLite can't be shared between servers.

Expected cost at that stage: roughly $10 to $15 a month plus the domain.

## Sources (checked 2026-12-15)

- Fly.io: [Free plan](https://docs.fly.io/about/free-plan), [pricing](https://fly.io/pricing/),
  [snapshot charges](https://community.fly.io/t/we-are-going-to-start-charging-for-volume-snapshots-from-january-2026/26202),
  [custom domains](https://docs.fly.io/networking/custom-domain)
- [Render free tier](https://render.com/docs/free), [Railway plans](https://docs.railway.com/pricing/plans),
  [Koyeb free tier](https://agentdeals.dev/vendor/koyeb),
  [PythonAnywhere free account changes](https://blog.pythonanywhere.com/221/)
- Oracle: [Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm),
  [2026 cut](https://infoq.com/news/2026/07/oracle-cloud-free-tier-limits/)
- [Hetzner 2026 prices](https://agentdeals.dev/hetzner-pricing-2026), [Neon free plan](https://neon.com/docs/introduction/free-plan)
