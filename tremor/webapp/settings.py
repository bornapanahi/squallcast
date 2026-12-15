"""Settings for the web app. Everything deployment-specific comes from environment
variables, so no secret or server detail is ever stored in the repository.

The product name is NOT set here: it lives in one place, `config.SITE_NAME`
(environment variable TREMOR_SITE_NAME), shared with the scorecard site.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from .. import config


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def db_url() -> str:
    """Where accounts and portfolios are stored. SQLite by default. To move to
    Postgres later, set TREMOR_APP_DB_URL=postgresql+psycopg://user:pass@host/dbname
    (the code uses SQLAlchemy, which speaks both)."""
    return config.sqlalchemy_url(os.environ.get("TREMOR_APP_DB_URL") or f"sqlite:///{config.DATA_DIR / 'app.sqlite'}")


# Cookies are marked Secure (sent over HTTPS only) unless TREMOR_DEV=1.
# Set TREMOR_DEV=1 only on your own computer, where the site runs on plain http.
DEV = _flag("TREMOR_DEV", "0")
# Set to 1 only when the app runs behind a reverse proxy you control that sets
# X-Forwarded-For. Otherwise anyone could fake their address and dodge rate limits.
TRUST_PROXY = _flag("TREMOR_TRUST_PROXY", "0")

# Who may create an account: "open" (anyone), "invite" (needs the invite code) or
# "closed". The default is "invite" because the product has not launched. The
# code itself is a secret: set TREMOR_INVITE_CODE on the server, never in the repo.
# In invite mode with no code set, sign-up is closed.
SIGNUP_MODE = os.environ.get("TREMOR_SIGNUP", "invite").strip().lower()
INVITE_CODE = os.environ.get("TREMOR_INVITE_CODE", "")

SESSION_IDLE_DAYS = 14        # signed out after this long without a visit
SESSION_MAX_DAYS = 60         # signed out after this long no matter what
PASSWORD_MIN, PASSWORD_MAX = 10, 200

# Rate limits: (how many, per how many seconds)
LOGIN_FAILS_PER_EMAIL = (5, 15 * 60)
LOGIN_FAILS_PER_IP = (20, 15 * 60)
SIGNUPS_PER_IP = (5, 60 * 60)
WRITES_PER_USER = (120, 60 * 60)      # portfolio edits; stops a script hammering the database


@dataclass(frozen=True)
class Plan:
    key: str
    label: str
    max_portfolios: int
    max_holdings: int
    daily: bool          # False = figures refresh once a week, True = after every daily run
    ranges: bool         # 90% range estimates
    history: bool        # past risk figures and CSV download
    alerts: bool         # notices when the estimated swing changes


# The free/Pro split from the project plan. There is no payment code: a user's
# plan is a column in the users table, changed with `python -m tremor.webapp.admin set-plan`.
# Every plan uses exactly the same method and numbers; plans differ only in
# how many portfolios, how often they refresh and which views are shown.
PLANS = {
    "free": Plan("free", "Free", max_portfolios=1, max_holdings=10, daily=False,
                 ranges=False, history=False, alerts=False),
    "pro": Plan("pro", "Pro", max_portfolios=50, max_holdings=100, daily=True,
                ranges=True, history=True, alerts=True),
}
ALERT_THRESHOLDS = (10, 20, 30, 50)   # % change in the estimated 1-week swing that triggers a notice
ALERT_DEFAULT = 20
ALERT_LOOKBACK_DAYS = 7               # compare with the estimate from up to a week earlier


def plan(key: str) -> Plan:
    return PLANS.get(key, PLANS["free"])
