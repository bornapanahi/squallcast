"""Database tables for accounts and portfolios.

This is a separate database from the price data and the forecast ledger. It is
the only one that holds personal data (email addresses and holdings).

Written with SQLAlchemy Core so the same code runs on SQLite now and Postgres
later: only the connection URL changes (see settings.db_url). Times are stored
as UTC text like 2026-12-15T10:00:00Z, which sorts correctly in both.

Schema changes: tables are created if missing. Once there are real users, use a
migration tool (Alembic) instead of editing tables by hand.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from . import settings

meta = sa.MetaData()

users = sa.Table(
    "users", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("email", sa.String(254), nullable=False, unique=True),     # stored lower-case
    sa.Column("password_hash", sa.String(255), nullable=False),          # Argon2id, never the password
    sa.Column("plan", sa.String(16), nullable=False, server_default="free"),
    sa.Column("created_at", sa.String(20), nullable=False),
    sa.Column("last_login_at", sa.String(20)),
)
sessions = sa.Table(
    "sessions", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("token_hash", sa.String(64), nullable=False, unique=True),  # SHA-256 of the cookie value
    sa.Column("user_id", sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
    sa.Column("csrf_token", sa.String(64), nullable=False),
    sa.Column("created_at", sa.String(20), nullable=False),
    sa.Column("last_seen_at", sa.String(20), nullable=False),
)
rate_events = sa.Table(
    "rate_events", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("bucket", sa.String(32), nullable=False),
    sa.Column("key", sa.String(64), nullable=False),      # a hash, never a raw email or address
    sa.Column("at", sa.String(20), nullable=False),
    sa.Index("ix_rate_lookup", "bucket", "key", "at"),
)
portfolios = sa.Table(
    "portfolios", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("user_id", sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
    sa.Column("name", sa.String(60), nullable=False),
    sa.Column("alerts_enabled", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("alert_threshold", sa.Integer, nullable=False, server_default=str(settings.ALERT_DEFAULT)),
    sa.Column("created_at", sa.String(20), nullable=False),
)
holdings = sa.Table(
    "holdings", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("portfolio_id", sa.ForeignKey("portfolios.id", ondelete="CASCADE"), nullable=False, index=True),
    sa.Column("ticker", sa.String(12), nullable=False),
    sa.Column("amount", sa.Float, nullable=False),
    sa.Column("unit", sa.String(6), nullable=False),      # 'shares' or 'usd'
    sa.UniqueConstraint("portfolio_id", "ticker"),
)
snapshots = sa.Table(
    "snapshots", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("portfolio_id", sa.ForeignKey("portfolios.id", ondelete="CASCADE"), nullable=False),
    sa.Column("as_of", sa.String(10), nullable=False),         # market date of the forecasts used
    sa.Column("holdings_hash", sa.String(64), nullable=False), # changes when the holdings are edited
    sa.Column("score", sa.Integer, nullable=False),
    sa.Column("value", sa.Float, nullable=False),
    sa.Column("sigma5", sa.Float, nullable=False),             # estimated 1-week sigma
    sa.Column("sigma21", sa.Float, nullable=False),            # estimated 1-month sigma
    sa.Column("detail", sa.Text, nullable=False),              # full result as JSON
    sa.Column("created_at", sa.String(20), nullable=False),
    sa.UniqueConstraint("portfolio_id", "as_of"),
)
alerts = sa.Table(
    "alerts", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("portfolio_id", sa.ForeignKey("portfolios.id", ondelete="CASCADE"), nullable=False, index=True),
    sa.Column("as_of", sa.String(10), nullable=False),
    sa.Column("from_as_of", sa.String(10), nullable=False),
    sa.Column("direction", sa.String(4), nullable=False),      # 'up' or 'down'
    sa.Column("sigma_from", sa.Float, nullable=False),
    sa.Column("sigma_to", sa.Float, nullable=False),
    sa.Column("created_at", sa.String(20), nullable=False),
    sa.Column("read_at", sa.String(20)),
    sa.UniqueConstraint("portfolio_id", "as_of"),
)

_engines: dict[str, sa.Engine] = {}


def engine(url: str | None = None) -> sa.Engine:
    url = url or settings.db_url()
    if url not in _engines:
        if url.startswith("sqlite:///"):
            from pathlib import Path
            Path(url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
        # pool_pre_ping: a free Neon database sleeps after 5 idle minutes and drops
        # open connections, so check each pooled connection before reusing it.
        eng = sa.create_engine(url, pool_pre_ping=True)
        if eng.dialect.name == "sqlite":
            @sa.event.listens_for(eng, "connect")
            def _pragmas(dbapi_con, _):            # SQLite needs these switched on per connection
                cur = dbapi_con.cursor()
                cur.execute("PRAGMA foreign_keys=ON")       # so deleting a user deletes their data
                cur.execute("PRAGMA journal_mode=WAL")      # readers do not block the writer
                cur.execute("PRAGMA busy_timeout=5000")
                cur.close()
        meta.create_all(eng)
        _engines[url] = eng
    return _engines[url]


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(now_: datetime, **kw) -> str:
    return iso(now_ - timedelta(**kw))
