"""Getting each day's results onto the live server, and backing up the accounts.

The daily job runs in GitHub Actions, not on the web server. After each run it
sends one compressed bundle to the server:

    ledger.sqlite      the forecast ledger (the server's copy; the release backup stays the master)
    riskmodel.npz      correlations and latest prices for portfolio risk (optional)
    site/              the built public pages (home, scorecard, about, privacy)

    python -m tremor.publish bundle out.tar.gz     # build the bundle from data/ and site_build/
    python -m tremor.publish send out.tar.gz       # send it to the server
    python -m tremor.publish store out.tar.gz      # keep it on a private release (servers load it at start)
    python -m tremor.publish backup                # fetch, encrypt and store a copy of the accounts
    python -m tremor.publish restore-db backup.tar.gz   # load a decrypted account backup into empty databases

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

import sqlalchemy as sa

from . import backup, config, ledger

ALLOWED_TOP = {"ledger.sqlite", "riskmodel.npz", "site"}
MAX_UPLOAD = int(os.environ.get("TREMOR_PUBLISH_MAX_MB", "400")) * 1024 * 1024
MAX_UNPACKED = 4 * MAX_UPLOAD
KEEP_SITES = 2                       # the live site plus the one before it
APP_BACKUP_TAG = os.environ.get("TREMOR_APP_BACKUP_TAG", "app-backups")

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


def _databases() -> dict[str, str]:
    """Name -> SQLAlchemy URL of the two databases with personal data."""
    from . import waitlist
    from .webapp import settings
    return {"app": settings.db_url(), "waitlist": waitlist.db_url()}


def _engine_for(name: str, url: str) -> sa.Engine:
    """Opening through the owning module creates any missing tables."""
    from . import waitlist
    from .webapp import store
    return store.engine(url) if name == "app" else waitlist._engine(url)


def _own_tables(name: str) -> list[str]:
    """The tables each part owns. Both may share one Postgres database."""
    from .webapp import store
    return list(store.meta.tables) if name == "app" else ["signups"]


def dump_database(url: str, only: list[str]) -> dict:
    """Every row of the listed tables, as JSON-ready values. Works on SQLite and Postgres."""
    eng = sa.create_engine(url)
    try:
        meta = sa.MetaData()
        meta.reflect(eng, only=[t for t in only if sa.inspect(eng).has_table(t)])
        out = {}
        with eng.connect() as con:
            for t in meta.sorted_tables:
                cols = [c.name for c in t.columns]
                rows = [list(r) for r in con.execute(sa.select(t))]
                out[t.name] = {"columns": cols, "rows": rows}
        return out
    finally:
        eng.dispose()


def restore_database(name: str, url: str, tables: dict) -> dict:
    """Load a dump into an EMPTY database (tables are created first). Refuses to
    write over existing rows. Returns rows loaded per table."""
    eng = _engine_for(name, url)
    meta = sa.MetaData()
    meta.reflect(eng, only=_own_tables(name))
    loaded = {}
    with eng.begin() as con:
        for t in meta.sorted_tables:                     # parents before children
            if t.name not in tables:
                continue
            if con.execute(sa.select(sa.func.count()).select_from(t)).scalar():
                raise SystemExit(f"table {t.name} already has rows; restore only into an empty database")
            data = tables[t.name]
            rows = [dict(zip(data["columns"], r)) for r in data["rows"]]
            if rows:
                con.execute(t.insert(), rows)
            loaded[t.name] = len(rows)
            if eng.dialect.name == "postgresql" and "id" in t.c and rows:
                con.execute(sa.text(f"SELECT setval(pg_get_serial_sequence('{t.name}', 'id'), "
                                    f"(SELECT MAX(id) FROM {t.name}))"))
    return loaded


def app_backup_bytes() -> bytes:
    """All account and waitlist rows as JSON files in a tar.gz (app.json, waitlist.json)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, url in _databases().items():
            data = json.dumps({"database": name, "tables": dump_database(url, _own_tables(name))}).encode()
            info = tarfile.TarInfo(f"{name}.json")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def restore_backup(path: Path) -> None:
    """Restore a decrypted backup (.tar.gz) into the databases set in the environment."""
    with tarfile.open(path, "r:gz") as tar:
        for m in tar.getmembers():
            name = m.name.removesuffix(".json")
            if name not in ("app", "waitlist") or not m.isfile():
                continue
            dump = json.loads(tar.extractfile(m).read())
            url = _databases()[name]
            print(name, restore_database(name, url, dump["tables"]))


# ------------------------------------------------------------------ the newest bundle, kept on GitHub
#
# Hosts without a lasting disk (Render's free plan) lose the ledger, risk model and pages
# whenever the server restarts. The daily job therefore also stores each bundle on a
# private release, and a fresh server fetches the newest one when it starts.

BUNDLE_TAG = os.environ.get("TREMOR_BUNDLE_TAG", "live-bundle")
KEEP_BUNDLES = 5


def bundle_name(now: datetime) -> str:
    return f"live-{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.tar.gz"


class _BundleRelease(backup.GitHubRelease):
    def create(self) -> None:
        self._gh("-X", "POST", f"repos/{self.repo}/releases", "-f", f"tag_name={self.tag}",
                 "-f", "name=Live site bundle", "-F", "prerelease=true",
                 "-f", "body=The newest pages, ledger copy and risk model for the live server, "
                       "which loads them when it starts. Rebuilt every evening; safe to lose.")


def store_bundle(bundle: Path, now: datetime | None = None) -> str:
    """Upload the bundle to the private release and keep only the newest few."""
    now = now or datetime.now(timezone.utc)
    rel = _BundleRelease(BUNDLE_TAG)
    assets = rel.assets()
    if assets is None:
        rel.create()
        assets = {}
    name = bundle_name(now)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / name
        shutil.copyfile(bundle, copy)
        rel.upload(copy)
    keep = sorted([n for n in assets if n.startswith("live-")] + [name])[-KEEP_BUNDLES:]
    for old in assets:
        if old.startswith("live-") and old not in keep:
            rel.delete(old)
    print(f"Stored {name}")
    return name


def _fetch_newest_bundle(dest: Path) -> str | None:
    """Download the newest stored bundle with a read-only GitHub token. None if not set up."""
    import httpx
    repo, tok = os.environ.get("TREMOR_BUNDLE_REPO", ""), os.environ.get("TREMOR_GITHUB_TOKEN", "")
    if not repo or not tok:
        return None
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    r = httpx.get(f"https://api.github.com/repos/{repo}/releases/tags/{BUNDLE_TAG}", headers=h, timeout=60, follow_redirects=True)
    r.raise_for_status()
    assets = sorted((a for a in r.json()["assets"] if a["name"].startswith("live-")), key=lambda a: a["name"])
    if not assets:
        return None
    a = assets[-1]
    with httpx.stream("GET", a["url"], headers=h | {"Accept": "application/octet-stream"},
                      follow_redirects=True, timeout=300) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in resp.iter_bytes():
                f.write(chunk)
    return a["name"]


def bootstrap(fetch=_fetch_newest_bundle) -> str:
    """On a fresh server with no ledger yet, load the newest stored bundle."""
    if config.LEDGER_PATH.exists():
        return "already has data"
    config.LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.LEDGER_PATH.parent / ".bootstrap.tar.gz"
    try:
        name = fetch(tmp)
        if not name:
            return "no stored bundle (TREMOR_BUNDLE_REPO / TREMOR_GITHUB_TOKEN not set, or none uploaded yet)"
        apply_bundle(tmp)
        return f"loaded {name}"
    finally:
        tmp.unlink(missing_ok=True)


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
    st = sub.add_parser("store"); st.add_argument("bundle", type=Path)
    sub.add_parser("backup")
    rd = sub.add_parser("restore-db"); rd.add_argument("path", type=Path)
    a = ap.parse_args()
    if a.cmd == "bundle":
        print(build_bundle(a.out))
    elif a.cmd == "send":
        print(json.dumps(send(a.bundle, force=a.force), indent=1))
    elif a.cmd == "store":
        store_bundle(a.bundle)
    elif a.cmd == "restore-db":
        restore_backup(a.path)
    else:
        fetch_backup()


if __name__ == "__main__":
    main()
