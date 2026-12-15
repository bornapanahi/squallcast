"""The account and waitlist code on a real Postgres server (the free Neon database
used in production). Skipped unless TREMOR_TEST_DATABASE_URL points at an EMPTY
test database, for example:

    TREMOR_TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@localhost/tremor_test python -m pytest tests/test_postgres.py

Every table in that database is dropped before each test.
"""
import os
import tarfile

import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from tremor import config, publish, waitlist
from tremor.webapp import settings, store

from test_webapp import PASSWORD, WEEK1, add_run, fake_prices, make_portfolio, signup

PG = config.sqlalchemy_url(os.environ.get("TREMOR_TEST_DATABASE_URL", ""))
pytestmark = pytest.mark.skipif(not PG.startswith("postgresql"), reason="no test Postgres configured")


@pytest.fixture
def pg(tmp_path, monkeypatch):
    eng = sa.create_engine(PG)
    with eng.begin() as con:
        con.execute(sa.text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    eng.dispose()
    store._engines.clear()
    waitlist._engines.clear()
    lpath = tmp_path / "ledger.sqlite"
    for d in WEEK1:
        add_run(lpath, d)
    monkeypatch.setattr(config, "LEDGER_PATH", lpath)
    monkeypatch.setattr(config, "SITE_DIR", tmp_path / "site")
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(tmp_path / "riskmodel.npz"))
    monkeypatch.setenv("TREMOR_APP_DB_URL", PG)
    monkeypatch.setenv("TREMOR_WAITLIST_DB_URL", PG)
    monkeypatch.setenv("TREMOR_PUBLISH_TOKEN", "pg-test-token")
    monkeypatch.setattr(settings, "SIGNUP_MODE", "open")
    from tremor.webapp import riskmodel
    close, meta = fake_prices()
    riskmodel.save(riskmodel.build_from_frames(close, meta))
    yield
    for e in list(store._engines.values()) + list(waitlist._engines.values()):
        e.dispose()
    store._engines.clear()
    waitlist._engines.clear()


def test_accounts_portfolios_and_waitlist_on_postgres(pg, tmp_path, monkeypatch):
    from tremor.webapp.server import create_app
    c = TestClient(create_app(), base_url="https://testserver", follow_redirects=False)
    signup(c, "dad@example.com", PASSWORD)
    url = make_portfolio(c)
    assert "%" in c.get(url).text
    with waitlist.connect() as con:
        s = waitlist.signup(con, "fan@example.com", consent=True)
        assert waitlist.confirm(con, s.token)
        assert waitlist.stats(con) == {"pending": 0, "confirmed": 1}

    r = c.get("/internal/backup", headers={"Authorization": "Bearer pg-test-token"})
    path = tmp_path / "b.tar.gz"
    path.write_bytes(r.content)
    with tarfile.open(path, "r:gz") as tar:
        assert sorted(tar.getnames()) == ["app.json", "waitlist.json"]

    # Restore into an empty Postgres and keep working: new rows get fresh ids.
    eng = sa.create_engine(PG)
    with eng.begin() as con:
        con.execute(sa.text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    eng.dispose()
    store._engines.clear()
    waitlist._engines.clear()
    publish.restore_backup(path)
    with store.engine().begin() as con:
        assert [u.email for u in con.execute(sa.select(store.users))] == ["dad@example.com"]
    c2 = TestClient(create_app(), base_url="https://testserver", follow_redirects=False)
    signup(c2, "mum@example.com", PASSWORD)
    with store.engine().begin() as con:
        assert con.execute(sa.select(sa.func.count()).select_from(store.users)).scalar() == 2
