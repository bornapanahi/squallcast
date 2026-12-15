"""Ledger backups: naming, pruning, the 'nothing was lost' check, and a full
restore -> run -> upload cycle against a fake GitHub release."""
import gzip
import shutil
from datetime import datetime, timezone

import pandas as pd
import pytest

from tremor import backup, config, ledger

H = config.HORIZONS


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def rows(as_of):
    return pd.DataFrame([dict(as_of=as_of, ticker=t, horizon=h, model="garch", sigma=0.02, mult90=1.6)
                         for t in ("AAA", "BBB") for h in H])


def add_run(path, as_of, now):
    with ledger.connect(path) as con:
        ledger.append_run(con, rows(as_of), method_version="1", data_source="t", code_version="x", now=now)


def test_names_sort_by_time_and_ignore_other_files():
    a = backup.snapshot_name(utc(2026, 12, 15, 23, 30))
    b = backup.snapshot_name(utc(2026, 12, 16, 23, 30))
    assert a == "ledger-20261215T233000Z.sqlite.gz"
    assert backup.newest([b, "notes.txt", a]) == b
    assert backup.newest(["notes.txt"]) is None


def test_prune_keeps_recent_days_and_one_copy_per_month():
    names = [backup.snapshot_name(utc(2026, m, d, 23)) for m, d in
             [(1, 5), (1, 20), (1, 30), (2, 2), (2, 27), (3, 10), (3, 11)]]
    gone = backup.plan_prune(names, now=utc(2026, 3, 12), keep_days=30)
    # Jan: keep only the 30th. Feb: the 2nd is older than 30 days and not month-end, so it goes.
    assert gone == [names[0], names[1], names[3]]
    assert backup.plan_prune(names[:1], now=utc(2030, 1, 1)) == []      # never delete the only copy


def test_check_extends_catches_lost_or_rewritten_history(tmp_path):
    p = tmp_path / "l.sqlite"
    add_run(p, "2026-12-11", utc(2026, 12, 11, 23))
    before = backup.summarize(p)
    add_run(p, "2026-12-14", utc(2026, 12, 14, 23))
    after = backup.summarize(p)
    assert backup.check_extends(before, after) == (True, "ok")
    assert not backup.check_extends(after, before)[0]                    # a run went missing

    other = tmp_path / "other.sqlite"                                     # different history, same length
    add_run(other, "2026-12-10", utc(2026, 12, 10, 23))
    add_run(other, "2026-12-14", utc(2026, 12, 14, 23))
    ok, msg = backup.check_extends(before, backup.summarize(other))
    assert not ok and "differs" in msg


class FakeRelease:
    """Stands in for the GitHub release with a folder."""

    def __init__(self, folder):
        self.dir = folder
        self.exists = False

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
    fake = FakeRelease(rel)
    monkeypatch.setattr(backup, "RELEASE", fake)
    monkeypatch.setattr(config, "LEDGER_PATH", tmp_path / "data" / "ledger.sqlite")
    monkeypatch.setattr(backup, "STATE_PATH", tmp_path / "state.json")
    return tmp_path, rel


def test_refuses_to_start_without_a_backup(env):
    with pytest.raises(SystemExit, match="Refusing to start a new, empty"):
        backup.restore()


def test_full_cycle_seed_restore_run_upload(env):
    tmp, rel = env
    seed_file = tmp / "seed.sqlite"
    add_run(seed_file, "2026-12-11", utc(2026, 12, 11, 23))
    backup.seed(seed_file, now=utc(2026, 12, 12, 1))
    with pytest.raises(SystemExit, match="only for the first copy"):
        backup.seed(seed_file)

    backup.restore()
    add_run(config.LEDGER_PATH, "2026-12-14", utc(2026, 12, 14, 23))       # the daily job
    backup.upload(now=utc(2026, 12, 14, 23, 5))
    names = sorted(p.name for p in rel.iterdir())
    assert names == ["ledger-20261212T010000Z.sqlite.gz", "ledger-20261214T230500Z.sqlite.gz"]
    with gzip.open(rel / names[-1]) as g:
        (tmp / "check.sqlite").write_bytes(g.read())
    assert len(backup.summarize(tmp / "check.sqlite")["runs"]) == 2

    backup.upload(now=utc(2026, 12, 14, 23, 6))                            # nothing new: no upload
    assert len(list(rel.iterdir())) == 2


def test_upload_refuses_if_someone_else_uploaded_meanwhile(env):
    tmp, rel = env
    seed_file = tmp / "seed.sqlite"
    add_run(seed_file, "2026-12-11", utc(2026, 12, 11, 23))
    backup.seed(seed_file, now=utc(2026, 12, 12, 1))
    backup.restore()
    shutil.copy(next(rel.iterdir()), rel / "ledger-20261213T000000Z.sqlite.gz")
    add_run(config.LEDGER_PATH, "2026-12-14", utc(2026, 12, 14, 23))
    with pytest.raises(SystemExit, match="was uploaded after"):
        backup.upload(now=utc(2026, 12, 14, 23, 5))


def test_upload_refuses_a_ledger_that_lost_runs(env):
    tmp, rel = env
    seed_file = tmp / "seed.sqlite"
    add_run(seed_file, "2026-12-11", utc(2026, 12, 11, 23))
    add_run(seed_file, "2026-12-14", utc(2026, 12, 14, 23))
    backup.seed(seed_file, now=utc(2026, 12, 15, 1))
    backup.restore()
    config.LEDGER_PATH.unlink()                                            # e.g. a fresh, empty file
    add_run(config.LEDGER_PATH, "2026-12-15", utc(2026, 12, 15, 23))
    with pytest.raises(SystemExit, match="Not uploading"):
        backup.upload(now=utc(2026, 12, 15, 23, 5))
