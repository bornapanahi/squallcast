"""Command-line tasks for the web app.

    python -m tremor.webapp.admin set-plan someone@example.com pro
    python -m tremor.webapp.admin refresh        # run after the daily job
    python -m tremor.webapp.admin users

There is no payment code. Until the legal review is done, Pro is switched on by
hand with set-plan (for example for testing with the first users).
"""
from __future__ import annotations

import argparse

import sqlalchemy as sa

from . import service, settings, store


def set_plan(email: str, plan: str) -> bool:
    if plan not in settings.PLANS:
        raise SystemExit(f"unknown plan {plan!r}; choose from {sorted(settings.PLANS)}")
    with store.engine().begin() as con:
        n = con.execute(sa.update(store.users).where(store.users.c.email == email.strip().lower())
                        .values(plan=plan)).rowcount
    return n == 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("set-plan")
    sp.add_argument("email")
    sp.add_argument("plan")
    sub.add_parser("refresh")
    sub.add_parser("users")
    a = ap.parse_args()
    if a.cmd == "set-plan":
        print("updated" if set_plan(a.email, a.plan) else "no account with that email")
    elif a.cmd == "refresh":
        print(service.refresh_all())
    else:
        with store.engine().begin() as con:
            for u in con.execute(sa.select(store.users).order_by(store.users.c.id)):
                print(u.id, u.email, u.plan, u.created_at)
