"""Price database backups: a restore -> top up -> upload cycle against a fake
release, and the check that a rebuilt (smaller) database cannot replace a backup."""
import shutil
from datetime import datetime, timezone

import pandas as pd
import pytest

from tremor import config, db, price_backup as pb


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def write_prices(path, tickers, days):
    with db.connect(path) as con:
        rows = [(t, d, 1, 1, 1, 1, 100) for t in tickers for d in days]
        db.upsert_prices(con, pd.DataFrame(rows, columns=["ticker", "date", "open", "high", "low", "close", "volume"]))


class FakeRelease:
    def __init__(self, folder):
        self.dir, self.exists = folder, False

    def assets(self):
        return {p.name: i for i, p in enumerate(sorted(self.dir.iterdir()))} if self.exists else None

    def create(self):
        self.exists = True

    def upload(self, path):
        shutil.copy(path, self.dir)

    def download(self, name, dest):
        shutil.copy(self.dir / name, dest)

    def delete(self, name):
        (self.dir / name).unlink()


@pytest.fixture
def env(tmp_path, monkeypatch):
    rel = tmp_path / "release"
    rel.mkdir()
    monkeypatch.setattr(pb, "RELEASE", FakeRelease(rel))
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "tremor.sqlite")
    return tmp_path, rel


def test_check_keeps_everything():
    assert pb.check_keeps_everything({"A": 5, "B": 3}, {"A": 6, "B": 3, "C": 1}) == (True, "ok")
    ok, msg = pb.check_keeps_everything({"A": 5, "GONE": 3}, {"A": 5})
    assert not ok and "GONE" in msg
    assert not pb.check_keeps_everything({"A": 5}, {"A": 4})[0]


def test_restore_without_backup_returns_false(env):
    assert pb.restore() is False
    assert not config.DB_PATH.exists()


def test_cycle_weekly_upload_restore_and_refuse_smaller(env):
    tmp, rel = env
    write_prices(config.DB_PATH, ["AAA", "DELISTED"], ["2026-12-10", "2026-12-11"])
    pb.upload(now=utc(2026, 12, 11, 23))                      # first copy seeds the release
    assert sorted(p.name for p in rel.iterdir()) == ["prices-20261211T230000Z.json",
                                                     "prices-20261211T230000Z.sqlite.gz"]
    write_prices(config.DB_PATH, ["AAA"], ["2026-12-14"])
    pb.upload(now=utc(2026, 12, 14, 23))                      # only 3 days later: skipped
    assert len(list(rel.iterdir())) == 2

    config.DB_PATH.unlink()                                   # cache wiped
    assert pb.restore() is True
    assert pb.summarize(config.DB_PATH) == {"AAA": 2, "DELISTED": 2}

    config.DB_PATH.unlink()                                   # rebuilt from a feed missing DELISTED
    write_prices(config.DB_PATH, ["AAA"], ["2026-12-10", "2026-12-11", "2026-12-18"])
    with pytest.raises(SystemExit, match="DELISTED"):
        pb.upload(now=utc(2026, 12, 18, 23))

    pb.restore(force=True)
    write_prices(config.DB_PATH, ["AAA"], ["2026-12-18"])
    pb.upload(now=utc(2026, 12, 18, 23))
    assert len(pb.snapshots(p.name for p in rel.iterdir())) == 2


def test_keeps_only_newest_copies(env, monkeypatch):
    tmp, rel = env
    monkeypatch.setattr(pb, "KEEP", 2)
    write_prices(config.DB_PATH, ["AAA"], ["2026-01-02"])
    for d in (1, 8, 15):
        pb.upload(now=utc(2026, 12, d, 23))
    names = sorted(p.name for p in rel.iterdir())
    assert pb.snapshots(names) == ["prices-20261208T230000Z.sqlite.gz", "prices-20261215T230000Z.sqlite.gz"]
    assert len(names) == 4                                    # each with its summary
