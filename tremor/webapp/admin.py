"""Command-line tasks for the web app.

    python -m tremor.webapp.admin refresh        # run after the daily job
    python -m tremor.webapp.admin users
"""
from __future__ import annotations

import argparse

import sqlalchemy as sa

from . import service, settings, store


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("refresh")
    sub.add_parser("users")
    a = ap.parse_args()
    if a.cmd == "refresh":
        print(service.refresh_all())
    else:
        with store.engine().begin() as con:
            for u in con.execute(sa.select(store.users).order_by(store.users.c.id)):
                print(u.id, u.email, u.created_at)
