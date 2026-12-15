"""Getting each day's results onto the live server, and backing up the accounts.

The daily job runs in GitHub Actions, not on the web server. After each run it
sends one compressed bundle to the server:

    ledger.sqlite      the forecast ledger (the server's copy; the release backup stays the master)
    riskmodel.npz      correlations and latest prices for portfolio risk (optional)
    site/              the built public pages (home, scorecard, about, privacy)

    python -m tremor.publish bundle out.tar.gz     # build the bundle from data/ and site_build/
    python -m tremor.publish send out.tar.gz       # send it to the server
    python -m tremor.publish backup                # fetch, encrypt and store a copy of the accounts

The server checks the bundle before using it (nothing outside the three names, the
ledger's hash chain verifies, and the new ledger keeps every run the server
already has), then swaps the files in place and refreshes every portfolio. A bad
bundle is refused and the site keeps serving the previous day.

Both server routes need the secret TREMOR_PUBLISH_TOKEN. With no token set on the
server, the routes do not exist.
"""
from __future__ import annotations

import argparse
import hmac
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import backup, config, ledger

ALLOWED_TOP = {"ledger.sqlite", "riskmodel.npz", "site"}
MAX_UPLOAD = int(os.environ.get("TREMOR_PUBLISH_MAX_MB", "400")) * 1024 * 1024
MAX_UNPACKED = 4 * MAX_UPLOAD
KEEP_SITES = 2                       # the live site plus the one before it
APP_BACKUP_TAG = os.environ.get("TREMOR_APP_BACKUP_TAG", "app-backups")
APP_FILES = ("app.sqlite", "waitlist.sqlite")

_lock = threading.Lock()


class Refused(Exception):
    """The bundle was not used. The message says why; nothing on the server changed."""


def token() -> str:
    return os.environ.get("TREMOR_PUBLISH_TOKEN", "")


def token_ok(header: str | None) -> bool:
    expected = token()
    if not expected or not header or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[len("Bearer "):].encode(), expected.encode())


def risk_model_path() -> Path:
    return Path(os.environ.get("TREMOR_RISK_MODEL", config.DATA_DIR / "riskmodel.npz"))


# ------------------------------------------------------------------ building (in Actions)

def build_bundle(out: Path, ledger_path: Path | None = None, risk_path: Path | None = None,
                 site_dir: Path | None = None) -> Path:
    ledger_path = ledger_path or config.LEDGER_PATH
    risk_path = risk_path or risk_model_path()
    site_dir = site_dir or config.SITE_DIR
    if not ledger_path.exists():
        raise SystemExit(f"no ledger at {ledger_path}")
    if not (site_dir / "index.html").exists():
        raise SystemExit(f"no built site at {site_dir} (run python -m tremor.site)")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "ledger.sqlite"
        src, dst = sqlite3.connect(ledger_path), sqlite3.connect(copy)
        try:
            src.backup(dst)                           # consistent copy
        finally:
            src.close(); dst.close()
        with tarfile.open(out, "w:gz") as tar:
            tar.add(copy, arcname="ledger.sqlite")
            if risk_path.exists():
                tar.add(risk_path, arcname="riskmodel.npz")
            tar.add(site_dir, arcname="site")
    return out


# ------------------------------------------------------------------ applying (on the server)

def _safe_extract(bundle: Path, dest: Path) -> None:
    total = 0
    with tarfile.open(bundle, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            parts = Path(m.name).parts
            if (not parts or Path(m.name).is_absolute() or ".." in parts or parts[0] not in ALLOWED_TOP
                    or not (m.isfile() or m.isdir())):
                raise Refused(f"unexpected entry in bundle: {m.name!r}")
            if parts[0] != "site" and (len(parts) != 1 or not m.isfile()):
                raise Refused(f"unexpected entry in bundle: {m.name!r}")
            total += m.size
            if total > MAX_UNPACKED:
                raise Refused("bundle unpacks to more than the size limit")
        tar.extractall(dest, members=members, filter="data")
    now = time.time()
    for p in dest.rglob("*"):
        os.utime(p, (now, now))     # fresh times, so the app's file caches notice the change


def _check_ledger(new: Path, current: Path, force: bool) -> dict:
    with ledger.connect(new) as con:
        ok, msg = ledger.verify_chain(con)
    if not ok:
        raise Refused(f"ledger hash chain does not verify: {msg}")
    after = backup.summarize(new)
    if current.exists() and not force:
        ok, msg = backup.check_extends(backup.summarize(current), after)
        if not ok:
            raise Refused(f"the new ledger would lose history ({msg}); send with --force only if this is intended")
    return after


def _swap_site(new_site: Path, site_dir: Path, stamp: str) -> None:
    """Point site_dir (a symlink) at the new pages in one atomic step."""
    parent = site_dir.parent
    target = parent / f"site-{stamp}"
    shutil.move(str(new_site), target)
    if site_dir.exists() and not site_dir.is_symlink():
        site_dir.rename(parent / f"site-{stamp}-old")         # first publish over a plain folder
    link = parent / f".site-link-{stamp}"
    link.symlink_to(target.name)
    os.replace(link, site_dir)
    live = site_dir.resolve()
    old = sorted((p for p in parent.glob("site-*") if p.is_dir() and p.resolve() != live),
                 key=lambda p: p.stat().st_mtime)
    for p in old[:max(0, len(old) - (KEEP_SITES - 1))]:
        shutil.rmtree(p, ignore_errors=True)


def apply_bundle(bundle: Path, force: bool = False, refresh: bool = True) -> dict:
    """Check a bundle and switch the live files to it. Raises Refused if it is not used."""
    if not _lock.acquire(blocking=False):
        raise Refused("another publish is in progress")
    try:
        ledger_path, risk_path, site_dir = config.LEDGER_PATH, risk_model_path(), config.SITE_DIR
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        # Unpack next to the live files, so the final moves stay on one disk and are atomic.
        stage = Path(tempfile.mkdtemp(prefix=".incoming-", dir=ledger_path.parent))
        try:
            _safe_extract(bundle, stage)
            if not (stage / "ledger.sqlite").is_file():
                raise Refused("bundle has no ledger.sqlite")
            if not (stage / "site" / "index.html").is_file():
                raise Refused("bundle has no site/index.html")
            summary = _check_ledger(stage / "ledger.sqlite", ledger_path, force)
            os.replace(stage / "ledger.sqlite", ledger_path)
            if (stage / "riskmodel.npz").is_file():
                risk_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(stage / "riskmodel.npz"), risk_path)
            site_dir.parent.mkdir(parents=True, exist_ok=True)
            _swap_site(stage / "site", site_dir, stamp)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        result = {"runs": len(summary["runs"]), "counts": summary["counts"], "published_at": stamp}
        if refresh:
            from .webapp import service
            result["refresh"] = service.refresh_all()
        return result
    finally:
        _lock.release()


def app_backup_bytes() -> bytes:
    """A consistent copy of the accounts and waitlist databases, as a tar.gz."""
    files = {"app.sqlite": _app_db_path(), "waitlist.sqlite": config.WAITLIST_DB}
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, path in files.items():
            if path is None or not path.exists():
                continue
            copy = Path(tmp) / name
            src, dst = sqlite3.connect(f"file:{path}?mode=ro", uri=True), sqlite3.connect(copy)
            try:
                src.backup(dst)
            finally:
                src.close(); dst.close()
            tar.add(copy, arcname=name)
    return buf.getvalue()


def _app_db_path() -> Path | None:
    from .webapp import settings
    url = settings.db_url()
    return Path(url[len("sqlite:///"):]) if url.startswith("sqlite:///") else None


# ------------------------------------------------------------------ clients (in Actions)

def _server_url() -> str:
    url = os.environ.get("TREMOR_PUBLISH_URL") or config.SITE_URL
    if not url or "example.com" in url:
        raise SystemExit("set TREMOR_SITE_URL (or TREMOR_PUBLISH_URL) to the live site's address")
    return url.rstrip("/")


def _headers() -> dict:
    if not token():
        raise SystemExit("TREMOR_PUBLISH_TOKEN is not set")
    return {"Authorization": f"Bearer {token()}"}


def send(bundle: Path, force: bool = False, attempts: int = 4) -> dict:
    import httpx
    url = f"{_server_url()}/internal/publish" + ("?force=1" if force else "")
    for i in range(attempts):
        try:
            with open(bundle, "rb") as f:
                r = httpx.post(url, content=f, headers=_headers() | {"Content-Type": "application/gzip"},
                               timeout=httpx.Timeout(600, connect=30))
        except httpx.HTTPError as e:
            err = f"network error: {e}"
        else:
            if r.status_code == 200:
                return r.json()
            if r.status_code < 500 and r.status_code != 429:
                raise SystemExit(f"server refused the bundle ({r.status_code}): {r.text[:500]}")
            err = f"server error {r.status_code}: {r.text[:300]}"
        if i + 1 < attempts:
            print(f"{err}; retrying in {20 * (i + 1)}s")
            time.sleep(20 * (i + 1))
    raise SystemExit(f"could not publish: {err}")


class _AppRelease(backup.GitHubRelease):
    def create(self) -> None:
        self._gh("-X", "POST", f"repos/{self.repo}/releases", "-f", f"tag_name={self.tag}",
                 "-f", "name=Account backups (encrypted)", "-F", "prerelease=true",
                 "-f", "body=Encrypted copies of the live server's account and waitlist databases. "
                       "See docs/hosting.md to restore. Do not delete.")


def app_backup_name(now: datetime) -> str:
    return f"app-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.tar.gz.enc"


def app_backup_time(name: str) -> datetime | None:
    if not (name.startswith("app-") and name.endswith(".tar.gz.enc")):
        return None
    try:
        return datetime.strptime(name[4:20], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_backup(now: datetime | None = None) -> str:
    """Download the server's account data, encrypt it and store it on the private release."""
    import httpx
    now = now or datetime.now(timezone.utc)
    passphrase = os.environ.get("TREMOR_BACKUP_PASSPHRASE", "")
    if len(passphrase) < 20:
        raise SystemExit("TREMOR_BACKUP_PASSPHRASE must be set (20+ characters) to back up account data")
    r = httpx.get(f"{_server_url()}/internal/backup", headers=_headers(), timeout=300)
    if r.status_code != 200:
        raise SystemExit(f"server did not send a backup ({r.status_code}): {r.text[:300]}")
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tar:
        names = tar.getnames()
    rel = _AppRelease(APP_BACKUP_TAG)
    assets = rel.assets()
    if assets is None:
        rel.create()
        assets = {}
    name = app_backup_name(now)
    with tempfile.TemporaryDirectory() as tmp:
        plain, enc = Path(tmp) / "app.tar.gz", Path(tmp) / name
        plain.write_bytes(r.content)
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-salt",
                        "-in", str(plain), "-out", str(enc), "-pass", "env:TREMOR_BACKUP_PASSPHRASE"],
                       check=True)
        rel.upload(enc)
    for old in backup.plan_prune(list(assets) + [name], now, parse=app_backup_time):
        rel.delete(old)
    print(f"Stored {name} ({', '.join(names) or 'no databases yet'})")
    return name


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bundle"); b.add_argument("out", type=Path)
    s = sub.add_parser("send"); s.add_argument("bundle", type=Path); s.add_argument("--force", action="store_true")
    sub.add_parser("backup")
    a = ap.parse_args()
    if a.cmd == "bundle":
        print(build_bundle(a.out))
    elif a.cmd == "send":
        print(json.dumps(send(a.bundle, force=a.force), indent=1))
    else:
        fetch_backup()


if __name__ == "__main__":
    main()
