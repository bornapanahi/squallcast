"""Tests for publishing each day's results to the live server and backing up accounts.

The promises being tested:
- the publish and backup routes only answer with the secret token (and don't exist without one);
- a good bundle replaces the ledger, risk model and pages, and the new pages are served at once;
- a bundle that would lose ledger history, or holds anything unexpected, is refused and changes nothing;
- old copies of the pages are cleaned up;
- the account backup can be restored into empty databases, and never over existing rows;
- a fresh server without a disk loads the newest stored bundle, and never replaces live data.
"""
import io
import os
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from tremor import backup, config, publish
from tremor.webapp import settings

from test_webapp import WEEK1, add_run, fake_prices  # noqa: E402  (shared fixtures)


def _can_symlink() -> bool:
    """Publishing swaps the live pages with a symlink. Windows only allows
    symlinks with Developer Mode on (or as admin); Linux hosts always can."""
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink("target", os.path.join(d, "link"))
            return True
        except OSError:
            return False


needs_symlinks = pytest.mark.skipif(
    not _can_symlink(),
    reason="this system cannot create symlinks (on Windows, turn on Developer Mode)",
)

TOKEN = "test-token-0123456789abcdef"


def make_site(path, text):
    path.mkdir(parents=True)
    (path / "index.html").write_text(f"<h1>{text}</h1>")
    (path / "scorecard").mkdir()
    (path / "scorecard" / "index.html").write_text(f"scorecard {text}")


@pytest.fixture
def server(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setattr(config, "LEDGER_PATH", live / "ledger.sqlite")
    monkeypatch.setattr(config, "SITE_DIR", live / "site")
    monkeypatch.setattr(config, "WAITLIST_DB", live / "waitlist.sqlite")
    monkeypatch.setenv("TREMOR_RISK_MODEL", str(live / "riskmodel.npz"))
    monkeypatch.setenv("TREMOR_APP_DB_URL", f"sqlite:///{live / 'app.sqlite'}")
    monkeypatch.setenv("TREMOR_PUBLISH_TOKEN", TOKEN)
    monkeypatch.delenv("TREMOR_WAITLIST_DB_URL", raising=False)
    monkeypatch.delenv("TREMOR_BUNDLE_REPO", raising=False)
    monkeypatch.delenv("TREMOR_GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(settings, "SIGNUP_MODE", "open")
    from tremor.webapp.server import create_app
    return TestClient(create_app(), base_url="https://testserver", follow_redirects=False)


def bundle(tmp_path, days, text, name="b.tar.gz"):
    src = tmp_path / f"src-{name}"
    src.mkdir()
    for d in days:
        add_run(src / "ledger.sqlite", d)
    make_site(src / "site", text)
    from tremor.webapp import riskmodel
    close, meta = fake_prices()
    riskmodel.save(riskmodel.build_from_frames(close, meta), src / "riskmodel.npz")
    return publish.build_bundle(tmp_path / name, src / "ledger.sqlite", src / "riskmodel.npz", src / "site")


def send(client, path, token=TOKEN, force=False):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/internal/publish" + ("?force=1" if force else ""),
                       content=path.read_bytes(), headers=headers)


def runs_in(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    finally:
        con.close()


def test_health_check_answers_before_anything_is_published(server):
    assert server.get("/healthz").text == "ok"
    assert server.get("/").status_code == 503                 # no pages yet: a clear message, not an error


def test_routes_need_the_token(server, tmp_path, monkeypatch):
    b = bundle(tmp_path, WEEK1[:2], "one")
    assert send(server, b, token=None).status_code == 404
    assert send(server, b, token="wrong").status_code == 404
    assert server.get("/internal/backup").status_code == 404
    monkeypatch.setenv("TREMOR_PUBLISH_TOKEN", "")
    assert send(server, b, token="").status_code == 404        # no token configured: route closed
    assert not config.LEDGER_PATH.exists()


@needs_symlinks
def test_good_bundle_goes_live_and_is_served(server, tmp_path):
    r = send(server, bundle(tmp_path, WEEK1[:2], "day one", "1.tar.gz"))
    assert r.status_code == 200, r.text
    assert r.json()["runs"] == 2
    assert config.SITE_DIR.is_symlink()
    assert "day one" in server.get("/").text
    assert runs_in(config.LEDGER_PATH) == 2
    assert publish.risk_model_path().exists()
    assert "no-store" in r.headers["cache-control"]

    r = send(server, bundle(tmp_path, WEEK1[:3], "day two", "2.tar.gz"))
    assert r.status_code == 200, r.text
    assert "day two" in server.get("/").text
    assert "day two" in server.get("/scorecard/").text
    assert runs_in(config.LEDGER_PATH) == 3
    # The market page reads the new ledger straight away.
    assert server.get("/market/").status_code == 200


@needs_symlinks
def test_old_page_copies_are_cleaned_up(server, tmp_path):
    for i in range(4):
        assert send(server, bundle(tmp_path, WEEK1[:i + 1], f"v{i}", f"{i}.tar.gz")).status_code == 200
    copies = [p for p in config.SITE_DIR.parent.glob("site-*") if p.is_dir()]
    assert len(copies) == publish.KEEP_SITES
    assert not list(config.SITE_DIR.parent.glob(".incoming-*"))
    assert not list(config.SITE_DIR.parent.glob(".upload-*"))


@needs_symlinks
def test_bundle_that_loses_history_is_refused(server, tmp_path):
    assert send(server, bundle(tmp_path, WEEK1[:3], "full", "1.tar.gz")).status_code == 200
    shorter = bundle(tmp_path, WEEK1[:2], "shorter", "2.tar.gz")
    r = send(server, shorter)
    assert r.status_code == 409 and "lose history" in r.text
    assert runs_in(config.LEDGER_PATH) == 3
    assert "<h1>full</h1>" in server.get("/").text
    # Only on purpose, with force.
    assert send(server, shorter, force=True).status_code == 200
    assert runs_in(config.LEDGER_PATH) == 2


@needs_symlinks
def test_different_history_is_refused(server, tmp_path):
    assert send(server, bundle(tmp_path, WEEK1[:2], "alpha-site", "1.tar.gz")).status_code == 200
    other = bundle(tmp_path, [WEEK1[0], WEEK1[2], WEEK1[3]], "beta-site", "2.tar.gz")
    assert send(server, other).status_code == 409
    assert "alpha-site" in server.get("/").text


def tar_with(tmp_path, entries):
    path = tmp_path / "evil.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


@pytest.mark.parametrize("name", ["../escape.txt", "/etc/passwd", "app.sqlite", "site/../../x", "ledger.sqlite/x"])
def test_unexpected_entries_are_refused(server, tmp_path, name):
    b = tar_with(tmp_path, [(name, b"x"), ("site/index.html", b"hi")])
    r = send(server, b)
    assert r.status_code == 409
    assert not config.LEDGER_PATH.exists() and not config.SITE_DIR.exists()
    assert not (tmp_path / "escape.txt").exists()


def test_garbage_is_refused(server, tmp_path):
    b = tmp_path / "junk.tar.gz"
    b.write_bytes(b"not a tarball")
    assert send(server, b).status_code == 409


def test_bundle_without_pages_is_refused(server, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    add_run(src / "ledger.sqlite", WEEK1[0])
    b = tar_with(tmp_path, [("ledger.sqlite", (src / "ledger.sqlite").read_bytes())])
    assert send(server, b).status_code == 409


def test_account_backup_round_trip(server, tmp_path, monkeypatch):
    from tremor import waitlist
    from tremor.webapp import store
    with store.engine().begin() as con:
        con.execute(store.users.insert().values(email="dad@example.com", password_hash="x", plan="free",
                                                created_at="2026-12-15T12:00:00Z"))
    with waitlist.connect() as con:
        waitlist.signup(con, "fan@example.com", consent=True)
    r = server.get("/internal/backup", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    path = tmp_path / "backup.tar.gz"
    path.write_bytes(r.content)
    with tarfile.open(path, "r:gz") as tar:
        assert sorted(tar.getnames()) == ["app.json", "waitlist.json"]
    # Restore into two fresh, empty databases.
    monkeypatch.setenv("TREMOR_APP_DB_URL", f"sqlite:///{tmp_path / 'new-app.sqlite'}")
    monkeypatch.setenv("TREMOR_WAITLIST_DB_URL", f"sqlite:///{tmp_path / 'new-waitlist.sqlite'}")
    publish.restore_backup(path)
    with store.engine().begin() as con:
        assert [u.email for u in con.execute(sa.select(store.users))] == ["dad@example.com"]
    with waitlist.connect() as con:
        assert con.execute("SELECT email FROM signups").fetchone()["email"] == "fan@example.com"
    # Never over existing rows.
    with pytest.raises(SystemExit):
        publish.restore_backup(path)


@needs_symlinks
def test_fresh_server_loads_the_stored_bundle(server, tmp_path):
    b = bundle(tmp_path, WEEK1[:2], "stored-day")

    def fetch(dest):
        dest.write_bytes(b.read_bytes())
        return "live-20261215T000000Z.tar.gz"

    assert publish.bootstrap(fetch) == "loaded live-20261215T000000Z.tar.gz"
    assert "stored-day" in server.get("/").text
    assert publish.bootstrap(fetch) == "already has data"          # never replaces live data
    assert publish.bootstrap(lambda dest: None).startswith("already")


def test_bootstrap_without_setup_does_nothing(server):
    assert publish.bootstrap().startswith("no stored bundle")
    assert not config.LEDGER_PATH.exists()


def test_account_backups_are_thinned_like_ledger_backups():
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    names = [publish.app_backup_name(datetime(2026, m, d, tzinfo=timezone.utc))
             for m, d in [(9, 1), (9, 20), (10, 3), (12, 1), (12, 14)]]
    gone = backup.plan_prune(names + ["ledger-20260101T000000Z.sqlite.gz"], now, parse=publish.app_backup_time)
    assert gone == [names[0]]                         # older than 30 days and not its month's newest
    assert publish.app_backup_time("app-garbage.tar.gz.enc") is None


def test_database_urls_are_accepted_as_hosts_print_them():
    neon = "postgresql://u:p@ep-x.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    assert config.sqlalchemy_url(neon).startswith("postgresql+psycopg://u:p@ep-x")
    assert config.sqlalchemy_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert config.sqlalchemy_url("sqlite:///x.sqlite") == "sqlite:///x.sqlite"
