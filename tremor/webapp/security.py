"""Passwords, sign-in sessions, CSRF protection and rate limits.

Plain-English summary of each protection:

Passwords   Never stored. We store an Argon2id hash (the current recommended
            algorithm), which is slow on purpose so stolen hashes are costly to crack.
Sessions    Signing in creates a long random token. The browser keeps it in a
            cookie that scripts cannot read (HttpOnly) and that is only sent over
            HTTPS (Secure). The database stores only a hash of the token, so a
            leaked database cannot be used to sign in as someone.
CSRF        Another website must not be able to submit forms as you. Every form
            carries a hidden random token that the other site cannot know, the
            cookie is SameSite=Lax, and a POST whose Origin header names another
            site is rejected.
Rate limits Repeated failed sign-ins are blocked per email and per network
            address; sign-ups are limited per address.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime
from urllib.parse import urlsplit

import sqlalchemy as sa
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from . import settings, store

_hasher = PasswordHasher()        # Argon2id with the library's recommended settings
_DUMMY_HASH = _hasher.hash("not-a-real-password")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s.]{2,}$")

SESSION_COOKIE = "session" if settings.DEV else "__Host-session"
CSRF_COOKIE = "csrf" if settings.DEV else "__Host-csrf"


# ------------------------------------------------------------------ passwords


def normalise_email(raw: str) -> str | None:
    email = (raw or "").strip().lower()
    return email if len(email) <= 254 and _EMAIL.match(email) else None


def password_problem(password: str, email: str = "") -> str | None:
    """Length-based rule, following current guidance (NIST 800-63B): long beats 'complex'."""
    if len(password) < settings.PASSWORD_MIN:
        return f"Use at least {settings.PASSWORD_MIN} characters."
    if len(password) > settings.PASSWORD_MAX:
        return f"Use at most {settings.PASSWORD_MAX} characters."
    if email and password.lower() in {email, email.split("@")[0]}:
        return "Choose a password that is not your email address."
    if len(set(password)) < 4:
        return "That password is too easy to guess."
    return None


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    """Takes about the same time whether or not the account exists, so response
    time does not reveal which emails have accounts."""
    try:
        _hasher.verify(stored_hash or _DUMMY_HASH, password[:settings.PASSWORD_MAX])
        return stored_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    return _hasher.check_needs_rehash(stored_hash)


# ------------------------------------------------------------------ sessions


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(con: sa.Connection, user_id: int, now: datetime | None = None) -> str:
    """Returns the cookie value. A new token on every sign-in (prevents session fixation)."""
    now = now or store.now()
    token = secrets.token_urlsafe(32)
    con.execute(sa.insert(store.sessions).values(
        token_hash=_digest(token), user_id=user_id, csrf_token=secrets.token_urlsafe(32),
        created_at=store.iso(now), last_seen_at=store.iso(now)))
    return token


def load_session(con: sa.Connection, token: str | None, now: datetime | None = None):
    """The (session, user) rows for a cookie value, or (None, None) if missing or expired."""
    if not token or len(token) > 200:
        return None, None
    now = now or store.now()
    row = con.execute(sa.select(store.sessions).where(store.sessions.c.token_hash == _digest(token))).first()
    if row is None:
        return None, None
    if (row.last_seen_at < store.ago(now, days=settings.SESSION_IDLE_DAYS)
            or row.created_at < store.ago(now, days=settings.SESSION_MAX_DAYS)):
        con.execute(sa.delete(store.sessions).where(store.sessions.c.id == row.id))
        return None, None
    if row.last_seen_at < store.ago(now, hours=1):          # at most one write per hour per session
        con.execute(sa.update(store.sessions).where(store.sessions.c.id == row.id)
                    .values(last_seen_at=store.iso(now)))
    user = con.execute(sa.select(store.users).where(store.users.c.id == row.user_id)).first()
    return (row, user) if user else (None, None)


def end_session(con: sa.Connection, token: str | None) -> None:
    if token:
        con.execute(sa.delete(store.sessions).where(store.sessions.c.token_hash == _digest(token)))


def end_all_sessions(con: sa.Connection, user_id: int) -> None:
    con.execute(sa.delete(store.sessions).where(store.sessions.c.user_id == user_id))


# ------------------------------------------------------------------ CSRF


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_ok(expected: str | None, submitted: str | None) -> bool:
    return bool(expected) and bool(submitted) and hmac.compare_digest(str(expected), str(submitted))


def origin_ok(origin: str | None, host: str | None) -> bool:
    """Browsers send Origin on form posts. If present it must be this site."""
    if not origin:
        return True                      # older clients omit it; the token check still applies
    if origin == "null" or not host:
        return False
    return urlsplit(origin).netloc.lower() == host.lower()


# ------------------------------------------------------------------ rate limits


def rate_key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def count_recent(con: sa.Connection, bucket: str, key: str, window: int, now: datetime | None = None) -> int:
    since = store.ago(now or store.now(), seconds=window)
    e = store.rate_events
    return con.execute(sa.select(sa.func.count()).select_from(e).where(
        e.c.bucket == bucket, e.c.key == rate_key(key), e.c.at >= since)).scalar_one()


def record(con: sa.Connection, bucket: str, key: str, now: datetime | None = None) -> None:
    now = now or store.now()
    e = store.rate_events
    con.execute(sa.insert(e).values(bucket=bucket, key=rate_key(key), at=store.iso(now)))
    if secrets.randbelow(50) == 0:       # occasional tidy-up of entries older than a day
        con.execute(sa.delete(e).where(e.c.at < store.ago(now, days=1)))


def allowed(con: sa.Connection, bucket: str, key: str, limit: tuple[int, int],
            now: datetime | None = None, count: bool = True) -> bool:
    """True if under the limit. With count=True the attempt itself is recorded."""
    if count_recent(con, bucket, key, limit[1], now) >= limit[0]:
        return False
    if count:
        record(con, bucket, key, now)
    return True
