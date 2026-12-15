"""Backups of the forecast ledger, kept as assets on a private GitHub release.

The ledger is the product's track record and can never be rebuilt, so every run
that changes it uploads a new, timestamped, compressed copy. Copies are never
overwritten: a run that goes wrong can at worst add one bad copy, and the good
ones before it stay.

    python -m tremor.backup restore   # download the newest copy into data/ledger.sqlite
    python -m tremor.backup upload    # check the ledger, then upload a new copy
    python -m tremor.backup seed      # one time only: upload an existing ledger as the first copy
    python -m tremor.backup list      # show the stored copies

Safety checks before any upload:
- the hash chain verifies (nothing was edited);
- the new ledger contains every run of the copy it started from, in the same
  order, and no table shrank (nothing was lost);
- nobody uploaded another copy since this one was restored.

Old copies are thinned out: every copy from the last 30 days is kept, and older
ones are kept as one per month (the newest of that month), forever.

Needs the GitHub CLI (`gh`) with access to the repository. In GitHub Actions it
uses the workflow's own token.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, ledger

TAG = os.environ.get("TREMOR_BACKUP_TAG", "ledger-backups")
STATE_PATH = config.DATA_DIR / "ledger_restored.json"
KEEP_DAYS = 30
TABLES = ("runs", "forecasts", "outcomes", "notes")
NAME_RE = re.compile(r"^ledger-(\d{8}T\d{6}Z)\.sqlite\.gz$")


# ------------------------------------------------------------ pure helpers

def snapshot_name(now: datetime) -> str:
    return f"ledger-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.sqlite.gz"


def snapshot_time(name: str) -> datetime | None:
    m = NAME_RE.match(name)
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) if m else None


def newest(names: list[str]) -> str | None:
    snaps = sorted(n for n in names if snapshot_time(n))
    return snaps[-1] if snaps else None


def plan_prune(names: list[str], now: datetime, keep_days: int = KEEP_DAYS, parse=None) -> list[str]:
    """Copies to delete: older than `keep_days` and not the newest of their month.
    The newest copy overall is always kept. `parse` reads a copy's time from its name."""
    parse = parse or snapshot_time
    snaps = sorted((parse(n), n) for n in names if parse(n))
    if not snaps:
        return []
    month_last: dict[str, str] = {}
    for t, n in snaps:
        month_last[f"{t:%Y-%m}"] = n          # sorted, so the last one wins
    cutoff = now - timedelta(days=keep_days)
    keep = set(month_last.values()) | {snaps[-1][1]}
    return [n for t, n in snaps if t < cutoff and n not in keep]


def summarize(path: Path) -> dict:
    """Row counts per table and the ordered list of run hashes."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
        runs = [r[0] for r in con.execute("SELECT run_hash FROM runs ORDER BY run_id")]
    finally:
        con.close()
    return {"counts": counts, "runs": runs}


def check_extends(before: dict, after: dict) -> tuple[bool, str]:
    """The new ledger must keep everything the old one had."""
    if after["runs"][:len(before["runs"])] != before["runs"]:
        return False, "the run history differs from the copy this job started from"
    for t in TABLES:
        if after["counts"][t] < before["counts"][t]:
            return False, f"table {t} shrank from {before['counts'][t]} to {after['counts'][t]} rows"
    return True, "ok"


# ------------------------------------------------------------ GitHub release I/O

class GitHubRelease:
    """The backup release, through the GitHub REST API (`gh api`)."""

    def __init__(self, tag: str, repo: str | None = None):
        self.tag = tag
        self.repo = repo or os.environ.get("GITHUB_REPOSITORY") or "{owner}/{repo}"

    @staticmethod
    def _gh(*args: str, binary: bool = False):
        r = subprocess.run(["gh", "api", *args], capture_output=True, text=not binary)
        if r.returncode:
            err = r.stderr if isinstance(r.stderr, str) else r.stderr.decode(errors="replace")
            where = next((a for a in args if a.startswith(("repos/", "https://"))), "")
            raise RuntimeError(f"gh api {where} failed: {err.strip() or r.stdout}")
        return r.stdout

    def info(self) -> dict | None:
        try:
            return json.loads(self._gh(f"repos/{self.repo}/releases/tags/{self.tag}"))
        except RuntimeError as e:
            if "404" in str(e) or "Not Found" in str(e):
                return None
            raise

    def assets(self) -> dict[str, int] | None:
        """Asset name -> id, or None if the release does not exist."""
        rel = self.info()
        if rel is None:
            return None
        out, page = {}, 1
        while True:
            batch = json.loads(self._gh(f"repos/{self.repo}/releases/{rel['id']}/assets?per_page=100&page={page}"))
            out.update({a["name"]: a["id"] for a in batch})
            if len(batch) < 100:
                return out
            page += 1

    def create(self) -> None:
        self._gh("-X", "POST", f"repos/{self.repo}/releases", "-f", f"tag_name={self.tag}",
                 "-f", "name=Forecast ledger backups", "-F", "prerelease=true",
                 "-f", "body=Automatic backups of the forecast ledger (data/ledger.sqlite). "
                       "Restore with `python -m tremor.backup restore`. Do not delete.")

    def upload(self, path: Path) -> None:
        rel = self.info()
        self._gh("-X", "POST", "-H", "Content-Type: application/gzip", "--input", str(path),
                 f"https://uploads.github.com/repos/{self.repo}/releases/{rel['id']}/assets?name={path.name}")

    def download(self, name: str, dest: Path) -> None:
        asset_id = self.assets()[name]
        dest.write_bytes(self._gh("-H", "Accept: application/octet-stream",
                                  f"repos/{self.repo}/releases/assets/{asset_id}", binary=True))

    def delete(self, name: str) -> None:
        asset_id = self.assets()[name]
        self._gh("-X", "DELETE", f"repos/{self.repo}/releases/assets/{asset_id}")


RELEASE = GitHubRelease(TAG)


def release_assets() -> list[str] | None:
    assets = RELEASE.assets()
    return None if assets is None else list(assets)


def ensure_release() -> list[str]:
    assets = release_assets()
    if assets is None:
        RELEASE.create()
        assets = []
    return assets


def verify(path: Path) -> None:
    with ledger.connect(path) as con:
        ok, msg = ledger.verify_chain(con)
    if not ok:
        raise SystemExit(f"Ledger check FAILED ({path}): {msg}")
    print(f"Ledger check OK: {msg}")


def _upload(path: Path, assets: list[str], now: datetime) -> str:
    name = snapshot_name(now)
    if name in assets:
        raise SystemExit(f"a copy named {name} already exists; refusing to overwrite it")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "ledger.sqlite"
        src, dst = sqlite3.connect(path), sqlite3.connect(copy)
        try:
            src.backup(dst)                       # consistent copy, even of a busy file
        finally:
            src.close(); dst.close()
        gz = Path(tmp) / name
        with open(copy, "rb") as f, gzip.open(gz, "wb") as g:
            shutil.copyfileobj(f, g)
        RELEASE.upload(gz)
    if name not in (release_assets() or []):
        raise SystemExit(f"upload of {name} did not show up on the release")
    print(f"Uploaded {name}")
    return name


def _prune(now: datetime) -> None:
    for name in plan_prune(release_assets() or [], now):
        RELEASE.delete(name)
        print(f"Removed old copy {name} (older than {KEEP_DAYS} days, not a month-end copy)")


# ------------------------------------------------------------ commands

def restore(force: bool = False) -> None:
    target = config.LEDGER_PATH
    if target.exists() and not force:
        raise SystemExit(f"{target} already exists. Use --force to replace it with the newest backup.")
    assets = release_assets()
    name = newest(assets or [])
    if not name:
        raise SystemExit(f"No ledger backup found on release '{TAG}'. Refusing to start a new, empty "
                         "ledger: that would silently restart the track record. Seed it once with "
                         "`python -m tremor.backup seed`.")
    with tempfile.TemporaryDirectory() as tmp:
        RELEASE.download(name, Path(tmp) / name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(Path(tmp) / name, "rb") as g, open(target, "wb") as f:
            shutil.copyfileobj(g, f)
    verify(target)
    state = summarize(target) | {"restored_from": name}
    STATE_PATH.write_text(json.dumps(state))
    print(f"Restored {name}: {state['counts']}")


def upload(now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    path = config.LEDGER_PATH
    if not STATE_PATH.exists():
        raise SystemExit("No restore record found. Run `python -m tremor.backup restore` before the "
                         "daily job, so the upload can check that nothing was lost.")
    before = json.loads(STATE_PATH.read_text())
    verify(path)
    after = summarize(path)
    ok, msg = check_extends(before, after)
    if not ok:
        raise SystemExit(f"Not uploading: {msg}.")
    if after["counts"] == before["counts"]:
        print("Ledger unchanged since restore; nothing to back up.")
        return
    assets = release_assets() or []
    if newest(assets) != before["restored_from"]:
        raise SystemExit(f"Not uploading: another copy ({newest(assets)}) was uploaded after this job "
                         f"restored {before['restored_from']}. Check both before going on.")
    name = _upload(path, assets, now)
    STATE_PATH.write_text(json.dumps(after | {"restored_from": name}))
    _prune(now)


def seed(path: Path, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    assets = ensure_release()
    if newest(assets):
        raise SystemExit(f"Release '{TAG}' already has backups ({newest(assets)}); seeding is only for the first copy.")
    verify(path)
    _upload(path, assets, now)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restore"); r.add_argument("--force", action="store_true")
    sub.add_parser("upload")
    s = sub.add_parser("seed"); s.add_argument("path", type=Path)
    sub.add_parser("list")
    a = ap.parse_args()
    if a.cmd == "restore":
        restore(a.force)
    elif a.cmd == "upload":
        upload()
    elif a.cmd == "seed":
        seed(a.path)
    else:
        for n in sorted(n for n in (release_assets() or []) if snapshot_time(n)):
            print(n)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(str(e))
