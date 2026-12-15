"""Email waitlist: signups, double opt-in confirmation and one-click unsubscribe.

    python -m tremor.waitlist stats            # how many people are waiting
    python -m tremor.waitlist export out.csv   # confirmed addresses, for the launch email

How it works (this is called "double opt-in"):
1. Someone enters an email and ticks the consent box. We store it as "pending".
2. We email them a confirmation link. Only after they click it do they count as
   "confirmed". This proves the address is theirs, keeps bots and typos off the
   list, and is what email providers and privacy laws expect.
3. Every email carries an unsubscribe link. Unsubscribing deletes the address
   completely; we do not keep a copy.

Pending signups that are never confirmed are deleted after PENDING_DAYS days.
Storage is a small SQLite file (config.WAITLIST_DB), separate from the ledger, or
any database SQLAlchemy speaks (for example Postgres) when TREMOR_WAITLIST_DB_URL is set.
"""
from __future__ import annotations

import csv
import os
import re
import secrets
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sqlalchemy as sa

from . import config

# Bump the version whenever the consent wording changes; each signup records the
# exact text it agreed to, which is the proof of consent if anyone ever asks.
CONSENT_VERSION = "2026-12-15"
CONSENT_TEXT = ("Email me when {name} opens, plus an occasional plain-English market risk recap. "
                "I can unsubscribe at any time with one click.")

PENDING_DAYS = 14          # unconfirmed signups are deleted after this
RESEND_MINUTES = 10        # don't send another confirmation email sooner than this

SCHEMA = """
CREATE TABLE IF NOT EXISTS signups (
    email            TEXT PRIMARY KEY,
    status           TEXT NOT NULL CHECK (status IN ('pending', 'confirmed')),
    token            TEXT NOT NULL UNIQUE,
    consent_text     TEXT NOT NULL,
    consent_version  TEXT NOT NULL,
    source           TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    confirm_sent_at  TEXT,
    confirmed_at     TEXT
)
"""

# Deliberately simple: one @, something before it, a dotted domain after it, no spaces.
# The confirmation email is the real test of whether an address works.
_EMAIL = re.compile(r"^[^@\s<>\"',;]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


def consent_text() -> str:
    return CONSENT_TEXT.format(name=config.SITE_NAME)


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def db_url() -> str:
    return config.sqlalchemy_url(os.environ.get("TREMOR_WAITLIST_DB_URL") or f"sqlite:///{config.WAITLIST_DB}")


_engines: dict[str, sa.Engine] = {}


def _engine(url: str) -> sa.Engine:
    if url not in _engines:
        if url.startswith("sqlite:///"):
            Path(url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
        eng = sa.create_engine(url, pool_pre_ping=True)
        with eng.begin() as c:
            c.execute(sa.text(SCHEMA))
        _engines[url] = eng
    return _engines[url]


class Row(tuple):
    """A result row readable both by position (row[0]) and by name (row["email"])."""

    def __new__(cls, values, keys):
        r = super().__new__(cls, values)
        r._keys = {k: i for i, k in enumerate(keys)}
        return r

    def __getitem__(self, k):
        return super().__getitem__(self._keys[k] if isinstance(k, str) else k)

    def keys(self):
        return list(self._keys)


class Result:
    def __init__(self, res):
        self.rowcount = res.rowcount
        self._rows = [Row(tuple(r), list(res.keys())) for r in res] if res.returns_rows else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class Connection:
    """A small wrapper so the queries below read like plain SQL with ? placeholders,
    whichever database is behind them."""

    def __init__(self, con: sa.Connection):
        self._con = con

    def execute(self, sql: str, params: tuple = ()) -> Result:
        parts = sql.split("?")
        if len(parts) - 1 != len(params):
            raise ValueError("placeholder count does not match the parameters")
        text = "".join(p + (f":p{i}" if i < len(params) else "") for i, p in enumerate(parts))
        return Result(self._con.execute(sa.text(text), {f"p{i}": v for i, v in enumerate(params)}))


@contextmanager
def connect(url: str | None = None):
    """A transaction on the waitlist database: committed on success, rolled back on error."""
    url = url or db_url()
    if "://" not in url:                          # a plain file path
        url = f"sqlite:///{url}"
    with _engine(url).begin() as con:
        yield Connection(con)


def normalize_email(raw: str | None) -> str | None:
    """Trimmed, lower-cased address, or None if it can't be an email address."""
    if not raw:
        return None
    email = raw.strip().lower()
    if len(email) > 254 or not _EMAIL.match(email) or len(email.split("@")[0]) > 64:
        return None
    return email


@dataclass
class Signup:
    outcome: str            # invalid | no_consent | send_confirmation | recently_sent | already_confirmed
    email: str | None = None
    token: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome not in ("invalid", "no_consent")


def purge_stale(con: Connection, now: datetime) -> int:
    cutoff = _iso(now - timedelta(days=PENDING_DAYS))
    return con.execute("DELETE FROM signups WHERE status = 'pending' AND created_at < ?", (cutoff,)).rowcount


def signup(con: Connection, raw_email: str | None, consent: bool, source: str = "",
           now: datetime | None = None) -> Signup:
    """Record a signup. The caller sends the confirmation email when the outcome is
    'send_confirmation'. Whatever the outcome, the visitor sees the same message, so
    the form can't be used to find out who is on the list."""
    now = now or datetime.now(timezone.utc)
    email = normalize_email(raw_email)
    if email is None:
        return Signup("invalid")
    if not consent:
        return Signup("no_consent", email)
    purge_stale(con, now)
    row = con.execute("SELECT * FROM signups WHERE email = ?", (email,)).fetchone()
    if row is not None and row["status"] == "confirmed":
        return Signup("already_confirmed", email)
    if row is not None and row["confirm_sent_at"] and \
            now - _parse(row["confirm_sent_at"]) < timedelta(minutes=RESEND_MINUTES):
        return Signup("recently_sent", email)
    token = secrets.token_urlsafe(24)
    con.execute(
        """INSERT INTO signups (email, status, token, consent_text, consent_version, source, created_at, confirm_sent_at)
           VALUES (?, 'pending', ?, ?, ?, ?, ?, ?)
           ON CONFLICT(email) DO UPDATE SET token = excluded.token, consent_text = excluded.consent_text,
               consent_version = excluded.consent_version, confirm_sent_at = excluded.confirm_sent_at""",
        (email, token, consent_text(), CONSENT_VERSION, source[:100], _iso(now), _iso(now)))
    return Signup("send_confirmation", email, token)


def confirm(con: Connection, token: str | None, now: datetime | None = None) -> bool:
    """Mark the signup with this token as confirmed. Clicking twice is fine."""
    if not token:
        return False
    now = now or datetime.now(timezone.utc)
    purge_stale(con, now)
    row = con.execute("SELECT status FROM signups WHERE token = ?", (token,)).fetchone()
    if row is None:
        return False
    if row["status"] == "pending":
        con.execute("UPDATE signups SET status = 'confirmed', confirmed_at = ? WHERE token = ?", (_iso(now), token))
    return True


def unsubscribe(con: Connection, token: str | None) -> bool:
    """Delete the address with this token. Returns False if it was already gone."""
    if not token:
        return False
    return con.execute("DELETE FROM signups WHERE token = ?", (token,)).rowcount > 0


def stats(con: Connection) -> dict:
    rows = con.execute("SELECT status, COUNT(*) FROM signups GROUP BY status").fetchall()
    out = {"pending": 0, "confirmed": 0}
    out.update({s: n for s, n in rows})
    return out


def confirmed(con: Connection) -> list[Row]:
    return con.execute("SELECT email, token, confirmed_at FROM signups WHERE status = 'confirmed' "
                       "ORDER BY confirmed_at").fetchall()


def unsubscribe_url(token: str) -> str:
    return f"{config.SITE_URL}/waitlist/unsubscribe/?t={token}"


def confirm_url(token: str) -> str:
    return f"{config.SITE_URL}/waitlist/confirm/?t={token}"


def main(argv: list[str]) -> None:
    with connect() as con:
        if argv[:1] == ["export"] and len(argv) == 2:
            with open(argv[1], "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["email", "confirmed_at", "unsubscribe_url"])
                for r in confirmed(con):
                    w.writerow([r["email"], r["confirmed_at"], unsubscribe_url(r["token"])])
            print(f"wrote {argv[1]}")
        else:
            purge_stale(con, datetime.now(timezone.utc))
            print(stats(con))


if __name__ == "__main__":
    main(sys.argv[1:])
