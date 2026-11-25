"""Copying the server's data to this computer, to try a newer version of the app on it.

The server (web.py --server) is the main copy and updates itself nightly; the laptop's
standalone app can be a test instance of the next version. "Pull data from the server"
makes the laptop's data folders a mirror of the server's (MIRRORED: data/ and workouts/,
less caches and per-computer files), after which a Reprocess shows what the new code makes
of real data.

The server lists its files with a SHA-256 each (manifest()) and serves them one by one,
both behind its password (an Authorization: Bearer header — the sign-in cookie is for
browsers). The laptop downloads only the files whose contents differ — after the first
pull that is just what changed — and removes the ones the server no longer has. Every file
it would overwrite or remove is moved to backups/ first: the laptop's own data before the
first pull stays in backups/before-first-pull, the previous pull's (with whatever a local
reprocess changed) in backups/before-last-pull."""

import hashlib
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import services
import storage

# Mirrored folders: published name -> local folder.
MIRRORED = {"data": storage.DATA_DIR, "workouts": storage.WORKOUTS_DIR}
# Not mirrored: caches each computer builds for itself, logs, locks, secrets, server state.
SKIPPED_DIRS = {"records_cache", "tile_cache", "logs"}
SKIPPED_FILES = {".job.lock", ".web_secret", "server_state.json"}
BACKUPS_DIR = storage.BASE_DIR / "backups"
FIRST_BACKUP = BACKUPS_DIR / "before-first-pull"
LAST_BACKUP = BACKUPS_DIR / "before-last-pull"
LINK_PATH = storage.BASE_DIR / ".server_link.json"  # {"url", "password"} — this computer only
MANIFEST_PATH = "/_ta/data/manifest"
FILE_PATH = "/_ta/data/file"
TIMEOUT_S = 60
CHUNK = 1 << 20


# --- Both sides -----------------------------------------------------------------------------


def files() -> dict[str, Path]:
    """Every mirrored file: {"data/fit/123.fit": its path}."""
    out = {}
    for name, root in MIRRORED.items():
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            rel = path.relative_to(root)
            if not path.is_file() or rel.parts[0] in SKIPPED_DIRS or path.name in SKIPPED_FILES or path.name.endswith(".part"):
                continue
            out[f"{name}/{rel.as_posix()}"] = path
    return out


_hashes: dict[tuple[str, int, int], str] = {}  # (path, size, mtime_ns) -> sha256: files rarely change


def sha256(path: Path) -> str:
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key not in _hashes:
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(CHUNK), b""):
                digest.update(block)
        _hashes[key] = digest.hexdigest()
    return _hashes[key]


# --- Server side ----------------------------------------------------------------------------


def manifest() -> dict:
    """{"files": {rel: [size, sha256]}, "busy": what's running or None} — busy: the files
    may be mid-rewrite, so a pull should wait."""
    return {
        "files": {rel: [path.stat().st_size, sha256(path)] for rel, path in files().items()},
        "busy": services.running_job(),
    }


def file_path(rel: str) -> Path | None:
    """The file a manifest path names — None for anything that isn't a mirrored file."""
    name, _, rest = rel.partition("/")
    root = MIRRORED.get(name)
    if root is None or not rest:
        return None
    root = root.resolve()
    target = (root / rest).resolve()
    if root not in target.parents or not target.is_file():
        return None
    if target.relative_to(root).parts[0] in SKIPPED_DIRS or target.name in SKIPPED_FILES or target.name.endswith(".part"):
        return None
    return target


# --- Laptop side ----------------------------------------------------------------------------


class PullError(Exception):
    """Something the user should be told (unreachable server, wrong password...)."""


def load_link() -> dict:
    """The server last pulled from: {"url", "password"} (either may be missing)."""
    try:
        return json.loads(LINK_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"url": os.environ.get("TA_SERVER_URL", "")}


def save_link(url: str, password: str) -> None:
    LINK_PATH.write_text(json.dumps({"url": url, "password": password}), encoding="utf-8")
    try:
        LINK_PATH.chmod(0o600)
    except OSError:  # (Windows)
        pass


def normalized_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = f"http://{url}"
    return url


def _open(url: str, password: str, path: str, query: dict | None = None):
    full = url + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
    request = urllib.request.Request(full, headers={"Authorization": f"Bearer {password}"})
    try:
        return urllib.request.urlopen(request, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise PullError("The server refused the password") from None
        if e.code == 404:
            raise PullError("The server doesn't offer its data yet — update it first (server/update.sh)") from None
        raise PullError(f"The server answered {e.code} {e.reason}") from None
    except (urllib.error.URLError, OSError) as e:
        raise PullError(f"Can't reach {url}: {getattr(e, 'reason', e)}") from None


def pull(url: str, password: str, progress: services.Progress = lambda _: None) -> str:
    """Mirror the server's data here (see the module docstring); returns a summary. One job
    at a time (services.exclusive_job)."""
    url = normalized_url(url)
    if not url:
        raise PullError("No server address")
    try:
        with services.exclusive_job("A pull from the server"):
            return _pull(url, password, progress)
    except services.Busy as e:
        return str(e)


def pull_message(url: str, password: str, progress: services.Progress = lambda _: None) -> str:
    """pull() as the text the front ends show, problems included."""
    try:
        return pull(url, password, progress)
    except PullError as e:
        return f"Pull failed: {e}"


URL_PROMPT = "Server address (e.g. http://192.168.88.100:8080):"
PASSWORD_PROMPT = "The server's password (TA_PASSWORD; remembered on this computer in .server_link.json):"
CONFIRM_PROMPT = (
    "Replace this computer's data with the server's?\n\n"
    "Its data/ and workouts/ folders become a copy of the server's — notes, marks and route names made here are "
    "replaced too. Only files that differ are downloaded (the first time: everything new, up to a few hundred MB). "
    "Every file replaced or removed is kept in backups/ (this computer's own data from before the first pull in "
    "backups/before-first-pull). Then press r to reprocess it with this version of the app."
)


def _pull(url: str, password: str, progress: services.Progress) -> str:
    progress(f"Asking {url} for its file list (checksumming takes a few seconds)...")
    with _open(url, password, MANIFEST_PATH) as response:
        remote = json.loads(response.read().decode("utf-8"))
    if remote.get("busy"):
        raise PullError(f"The server is busy ({remote['busy']}) — pull again when it's done")
    save_link(url, password)
    wanted: dict[str, tuple[int, str]] = {rel: (size, digest) for rel, (size, digest) in remote["files"].items()}
    local = files()
    progress("Comparing with this computer's files...")
    fetch = [
        rel for rel, (size, digest) in wanted.items()
        if rel not in local or local[rel].stat().st_size != size or sha256(local[rel]) != digest
    ]
    remove = [rel for rel in local if rel not in wanted]
    backup = _backup_dir()
    for rel in remove:
        _move_to_backup(local[rel], rel, backup)
    total = sum(wanted[rel][0] for rel in fetch)
    done = 0
    for n, rel in enumerate(fetch, start=1):
        progress(f"Downloading {n}/{len(fetch)} ({done / 1e6:.0f} of {total / 1e6:.0f} MB): {rel}")
        target = _local_path(rel)
        if target.exists():
            _move_to_backup(target, rel, backup)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        with _open(url, password, FILE_PATH, {"path": rel}) as response, open(partial, "wb") as out:
            shutil.copyfileobj(response, out, CHUNK)
        if partial.stat().st_size != wanted[rel][0] or sha256(partial) != wanted[rel][1]:
            partial.unlink()
            raise PullError(f"{rel} changed on the server while downloading — pull again")
        os.replace(partial, target)
        done += wanted[rel][0]
    kept = len(wanted) - len(fetch)
    message = (
        f"Pulled from {url}: {len(fetch)} file(s) downloaded ({total / 1e6:.0f} MB), "
        f"{len(remove)} removed, {kept} already the same"
    )
    if fetch or remove:
        message += f"; replaced files are in {backup}"
    return message + " — press r to reprocess them with this version"


def _local_path(rel: str) -> Path:
    name, _, rest = rel.partition("/")
    root = MIRRORED.get(name)
    target = (root / rest).resolve() if root else None
    if root is None or not rest or root.resolve() not in target.parents:
        raise PullError(f"Unexpected path from the server: {rel}")
    return target


def _backup_dir() -> Path:
    """Where this pull's replaced files go: the first pull's stay for good, every later
    pull's replace the one before."""
    if not FIRST_BACKUP.exists():
        return FIRST_BACKUP
    shutil.rmtree(LAST_BACKUP, ignore_errors=True)
    return LAST_BACKUP


def _move_to_backup(path: Path, rel: str, backup: Path) -> None:
    target = backup / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(path, target)
