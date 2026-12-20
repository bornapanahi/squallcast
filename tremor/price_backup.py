"""Backups of the price database, kept as assets on a private GitHub release.

Why: the free price feed (Yahoo) drops a company's whole history soon after it
leaves the market. Our database still has those prices, but it only lives in
the GitHub Actions cache, which can be wiped. If that happened, a fresh download
would silently lose every company that has left since (Kenvue and Warner Bros.
Discovery already had by Dec 2026). These backups stop that.

    python -m tremor.price_backup restore   # newest copy -> data/tremor.sqlite
    python -m tremor.price_backup upload    # check, then upload a new copy (at most weekly)
    python -m tremor.price_backup list      # show the stored copies

Each copy is a compressed database plus a small JSON summary (rows per ticker).
Before uploading, the new database is compared with the newest copy's summary:
no ticker may disappear and no ticker may lose rows. A database rebuilt from
scratch therefore cannot replace a fuller backup. Copies are never overwritten;
the newest KEEP copies are kept.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from .backup import GitHubRelease

TAG = os.environ.get("TREMOR_PRICE_BACKUP_TAG", "price-backups")
KEEP = 4                      # newest copies kept
MIN_AGE = timedelta(days=6)   # upload at most about once a week
NAME_RE = re.compile(r"^prices-(\d{8}T\d{6}Z)\.sqlite\.gz$")


class PriceRelease(GitHubRelease):
    def create(self) -> None:
        self._gh("-X", "POST", f"repos/{self.repo}/releases", "-f", f"tag_name={self.tag}",
                 "-f", "name=Price database backups", "-F", "prerelease=true",
                 "-f", "body=Automatic backups of the price database (data/tremor.sqlite). "
                       "They keep companies the free price feed no longer has. "
                       "Restore with `python -m tremor.price_backup restore`. Do not delete.")

    def upload(self, path: Path) -> None:
        rel = self.info()
        kind = "application/gzip" if path.suffix == ".gz" else "application/json"
        self._gh("-X", "POST", "-H", f"Content-Type: {kind}", "--input", str(path),
                 f"https://uploads.github.com/repos/{self.repo}/releases/{rel['id']}/assets?name={path.name}")


RELEASE = PriceRelease(TAG)


# ------------------------------------------------------------ pure helpers

def snapshot_name(now: datetime) -> str:
    return f"prices-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.sqlite.gz"


def summary_name(snapshot: str) -> str:
    return snapshot.replace(".sqlite.gz", ".json")


def snapshot_time(name: str) -> datetime | None:
    m = NAME_RE.match(name)
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) if m else None


def snapshots(names) -> list[str]:
    return sorted(n for n in names if snapshot_time(n))


def summarize(path: Path) -> dict[str, int]:
    """Rows per ticker."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return dict(con.execute("SELECT ticker, COUNT(*) FROM prices GROUP BY ticker").fetchall())
    finally:
        con.close()


def check_keeps_everything(before: dict[str, int], after: dict[str, int]) -> tuple[bool, str]:
    lost = sorted(t for t in before if t not in after)
    if lost:
        return False, f"{len(lost)} tickers would be lost ({', '.join(lost[:10])}{' ...' if len(lost) > 10 else ''})"
    shrunk = sorted(t for t in before if after[t] < before[t])
    if shrunk:
        return False, f"{len(shrunk)} tickers have fewer rows ({', '.join(shrunk[:10])})"
    return True, "ok"


# ------------------------------------------------------------ commands

def _assets() -> list[str]:
    a = RELEASE.assets()
    return [] if a is None else list(a)


def restore(force: bool = False) -> bool:
    """Returns True if a copy was restored, False if there is none yet."""
    target = config.DB_PATH
    if target.exists() and not force:
        raise SystemExit(f"{target} already exists. Use --force to replace it with the newest backup.")
    snaps = snapshots(_assets())
    if not snaps:
        print(f"No price backup on release '{TAG}' yet.")
        return False
    name = snaps[-1]
    with tempfile.TemporaryDirectory() as tmp:
        RELEASE.download(name, Path(tmp) / name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(Path(tmp) / name, "rb") as g, open(target, "wb") as f:
            shutil.copyfileobj(g, f)
    s = summarize(target)
    print(f"Restored {name}: {len(s)} tickers, {sum(s.values())} rows")
    return True


def upload(now: datetime | None = None, force: bool = False) -> None:
    now = now or datetime.now(timezone.utc)
    path = config.DB_PATH
    if not path.exists():
        raise SystemExit(f"{path} does not exist; nothing to back up.")
    assets = RELEASE.assets()
    if assets is None:
        RELEASE.create()
        assets = {}
    snaps = snapshots(assets)
    if snaps and not force and now - snapshot_time(snaps[-1]) < MIN_AGE:
        print(f"Newest price backup ({snaps[-1]}) is under {MIN_AGE.days} days old; skipping.")
        return
    after = summarize(path)
    if snaps:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.json"
            RELEASE.download(summary_name(snaps[-1]), p)
            before = json.loads(p.read_text())
        ok, msg = check_keeps_everything(before, after)
        if not ok:
            raise SystemExit(f"Not uploading: compared with {snaps[-1]}, {msg}. The database was "
                             "probably rebuilt from the free feed. Restore the backup instead: "
                             "python -m tremor.price_backup restore --force")
    name = snapshot_name(now)
    if name in assets:
        raise SystemExit(f"a copy named {name} already exists; refusing to overwrite it")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "prices.sqlite"
        src, dst = sqlite3.connect(path), sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            src.close(); dst.close()
        gz = Path(tmp) / name
        with open(copy, "rb") as f, gzip.open(gz, "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g)
        js = Path(tmp) / summary_name(name)
        js.write_text(json.dumps(after))
        RELEASE.upload(js)            # summary first: a copy is only used once its .gz exists
        RELEASE.upload(gz)
    if name not in _assets():
        raise SystemExit(f"upload of {name} did not show up on the release")
    print(f"Uploaded {name}: {len(after)} tickers, {sum(after.values())} rows")
    for old in snapshots(_assets())[:-KEEP]:
        RELEASE.delete(old)
        if summary_name(old) in _assets():
            RELEASE.delete(summary_name(old))
        print(f"Removed old copy {old}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restore"); r.add_argument("--force", action="store_true")
    u = sub.add_parser("upload"); u.add_argument("--force", action="store_true",
                                                 help="upload even if the newest copy is recent")
    sub.add_parser("list")
    a = ap.parse_args()
    if a.cmd == "restore":
        restore(a.force)
    elif a.cmd == "upload":
        upload(force=a.force)
    else:
        for n in snapshots(_assets()):
            print(n)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(str(e))
