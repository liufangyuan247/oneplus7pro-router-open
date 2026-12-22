"""Native Termux updater, outside the application kernel. Stdlib only.

Reads a local release inbox and optional GitHub Releases channel. Stops only at
idle, backs up SQLite, switches source atomically, probes health, rolls back.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

APP = Path.home() / "router-apps/studioos"
UPDATES = APP / "updates"
SERVICE = Path.home() / "router-stack/services/studioos"
CLIENT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RELEASE_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}")
_next_channel_check = 0


def write_json(path, value):
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(pending, path)


def status(state, **details):
    value = {"state": state, "checked_at": datetime.now(timezone.utc).isoformat(), **details}
    write_json(UPDATES / "status.json", value)
    print(json.dumps(value), flush=True)


def request(url, *, token=None, binary=False):
    if not url.startswith("https://api.github.com/"):
        raise ValueError("Only the GitHub API release channel is supported")
    headers = {"User-Agent": "StudioOS-Termux-Updater", "Accept": "application/octet-stream" if binary else "application/vnd.github+json"}
    req = urllib.request.Request(url, headers=headers)
    if token:
        # GitHub assets redirect to object storage. Never forward the API token.
        req.add_unredirected_header("Authorization", "Bearer " + token)
    with CLIENT.open(req, timeout=30) as response:
        return response.read() if binary else json.load(response)


def github_candidate(config):
    repository = config.get("github_repository")
    if not repository:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid GitHub repository")
    token_path = APP / "config/github-release-token"
    if token_path.exists() and token_path.stat().st_mode & 0o077:
        raise ValueError("GitHub token file permissions must be 0600")
    token = token_path.read_text().strip() if token_path.is_file() else None
    try:
        release = request(f"https://api.github.com/repos/{repository}/releases/latest", token=token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # GitHub also returns 404 when an accessible repository has no
            # published stable release. Verify Contents access before labeling
            # it a credential failure; repository metadata alone is insufficient.
            try:
                request(f"https://api.github.com/repos/{repository}/releases?per_page=1", token=token)
            except urllib.error.HTTPError as listing_error:
                if listing_error.code not in {401, 403, 404}:
                    raise
            else:
                status("NO_RELEASE_AVAILABLE", repository=repository,
                       message="Repository accessible; waiting for a published stable release")
                return None
        if exc.code in {401, 403, 404}:
            status("CHANNEL_AUTH_REQUIRED", repository=repository,
                   message="Private repository requires a read-only Contents token; local inbox remains active")
            return None
        raise
    if release.get("draft") or release.get("prerelease") or not release.get("tag_name", "").startswith("studioos-v"):
        status("NO_MATCHING_RELEASE", repository=repository,
               message="Latest release does not match the stable studioos-v channel")
        return None
    assets = {a["name"]: a for a in release.get("assets", [])}
    if not {"update.json", "release.json", "release.tar.gz"} <= assets.keys():
        status("RELEASE_INCOMPLETE", repository=repository, tag=release.get("tag_name"),
               missing_assets=sorted({"update.json", "release.json", "release.tar.gz"} - assets.keys()))
        return None
    update_bytes = request(assets["update.json"]["url"], token=token, binary=True)
    update = json.loads(update_bytes)
    if update.get("built_at", "") <= json.loads((APP / "current/release.json").read_text()).get("built_at", ""):
        status("UP_TO_DATE", repository=repository, tag=release.get("tag_name"))
        return None
    release_id = update["release_id"]
    if not RELEASE_ID.fullmatch(release_id):
        raise ValueError("Invalid release ID")
    if (APP / "current").resolve().name == release_id:
        status("UP_TO_DATE", repository=repository, tag=release.get("tag_name"))
        return None
    candidate = UPDATES / "downloads" / release_id
    candidate.mkdir(parents=True, exist_ok=True)
    for name in ("release.json", "release.tar.gz"):
        path = candidate / name
        expected = update["manifest_sha256" if name == "release.json" else "archive_sha256"]
        if not path.is_file() or digest(path) != expected:
            raw = request(assets[name]["url"], token=token, binary=True)
            path.with_suffix(".partial").write_bytes(raw)
            os.replace(path.with_suffix(".partial"), path)
    write_json(candidate / "update.json", update)
    return candidate


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def api(path):
    config = dict(line.split("=", 1) for line in (APP / "config/runtime.env").read_text().splitlines()
                  if line and not line.startswith("#"))
    host = json.loads(config["STUDIOOS_LISTEN_HOST"])
    port = int(json.loads(config["STUDIOOS_LISTEN_PORT"]))
    with CLIENT.open(f"http://{host}:{port}{path}", timeout=5) as response:
        return json.load(response)


def busy():
    try:
        return api("/api/workbench/runtime-status")["busy"]
    except (urllib.error.HTTPError, json.JSONDecodeError) as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code != 404:
            raise
        # Initial upgrade from a version without the generic status endpoint.
        # Older SPA routing returns index.html with 200 for unknown API paths.
        finance = api("/api/ai/sessions?status=all&limit=200")
        if any(row.get("running") for row in finance):
            return True
        with sqlite3.connect(APP / "data/studio_os.db") as db:
            return bool(db.execute("SELECT COUNT(*) FROM studio_assistant_sessions WHERE status IN ('RUNNING','STOPPING','CLEARING')").fetchone()[0]
                        + db.execute("SELECT COUNT(*) FROM operations WHERE status='RUNNING'").fetchone()[0])


def control(action):
    subprocess.run(["sv", "-w", "150", action, str(SERVICE)], check=True, timeout=155, capture_output=True)


def healthy():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            if api("/api/health").get("status") == "ok" and api("/finance/api/health").get("status") == "healthy":
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def validate(candidate):
    update = json.loads((candidate / "update.json").read_text())
    if update.get("spec") != "studioos.release/v1" or not RELEASE_ID.fullmatch(update.get("release_id", "")):
        raise ValueError("Unsupported release descriptor")
    for name, key in (("release.json", "manifest_sha256"), ("release.tar.gz", "archive_sha256")):
        if digest(candidate / name) != update[key]:
            raise ValueError("Release checksum mismatch: " + name)
    manifest = json.loads((candidate / "release.json").read_text())
    if manifest["release_id"] != update["release_id"] or update.get("schema_policy") != "additive":
        raise ValueError("Unattended updates require matching identity and additive schema policy")
    current_lock = (APP / "requirements.lock.txt").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(current_lock).hexdigest() != update["runtime_lock_sha256"]:
        status("RUNTIME_UPDATE_REQUIRED", release_id=update["release_id"])
        return None
    with tarfile.open(candidate / "release.tar.gz") as archive:
        members = archive.getmembers()
        names = [m.name for m in members]
        if len(names) != len(set(names)) or set(names) != set(manifest["source"]) | {"release.json"}:
            raise ValueError("Invalid release file catalog")
        for member in members:
            path = Path(member.name)
            if (not member.isfile() or path.is_absolute() or ".." in path.parts or "\\" in member.name
                    or (member.name != "release.json" and not any(member.name.startswith(prefix) for prefix in
                        ("apps/api/", "apps/ui-host/", "tools/ui-builder/", "apps/web/dist/", "apps/finance-web/dist/", "policy-packs/")))):
                raise ValueError("Unsafe release member")
            if member.name != "release.json" and hashlib.sha256(archive.extractfile(member).read()).hexdigest() != manifest["source"][member.name]:
                raise ValueError("Source checksum mismatch")
        if json.load(archive.extractfile("release.json")) != manifest:
            raise ValueError("Embedded manifest mismatch")
    return update


def switch(release_id):
    subprocess.run(["python", str(APP / "select-release.py"), release_id], check=True, capture_output=True, timeout=10)


def restore_databases(backup):
    # Only called with the service down and mutation admission closed. Both
    # snapshots belong to the exact idle point before this attempted upgrade.
    for name in ("taxdesk.db", "studio_os.db"):
        target = APP / "data" / name
        temporary = target.with_suffix(".restore")
        with sqlite3.connect(backup / name) as source, sqlite3.connect(temporary) as destination:
            source.backup(destination)
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        os.replace(temporary, target)


def recover_pending():
    pending = UPDATES / "in-progress.json"
    if not pending.is_file():
        return
    journal = json.loads(pending.read_text())
    previous, target = journal["previous"], journal["release_id"]
    if not RELEASE_ID.fullmatch(previous) or not RELEASE_ID.fullmatch(target):
        raise ValueError("Invalid update recovery journal")
    # Complete or roll back a transaction interrupted by a process/device exit.
    if (APP / "current").resolve().name == target and healthy():
        status("RECOVERED_UPDATED", release_id=target)
    else:
        control("down")
        backup = Path.home() / "router-data/backups/studioos/updates" / target
        if journal.get("backup_ready"):
            restore_databases(backup)
        switch(previous)
        control("up")
        if not healthy():
            raise RuntimeError("Recovery needs attention")
        write_json(UPDATES / "failed.json", {"release_id": target, "previous": previous})
        status("RECOVERED_ROLLBACK", release_id=target, previous=previous)
    (APP / "data/.update-drain").unlink(missing_ok=True)
    (APP / ".maintenance-lock").rmdir()
    pending.unlink()


def apply(candidate, update):
    release_id = update["release_id"]
    previous = (APP / "current").resolve().name
    if previous == release_id:
        return
    failed = UPDATES / "failed.json"
    if failed.is_file() and json.loads(failed.read_text()).get("release_id") == release_id:
        status("FAILED_RELEASE_BLOCKED", release_id=release_id)
        return
    if busy():
        status("DEFERRED_BUSY", release_id=release_id)
        return
    release = APP / "releases" / release_id
    if not release.exists():
        subprocess.run(["python", str(APP / "stage-release.py"), str(candidate)], check=True, timeout=120, capture_output=True)
    # Revalidate a staged release as well; a partial/stale directory cannot skip checks.
    manifest = json.loads((candidate / "release.json").read_text())
    if json.loads((release / "release.json").read_text()) != manifest:
        raise ValueError("Staged manifest mismatch")
    for relative, expected in manifest["source"].items():
        if digest(release / relative) != expected:
            raise ValueError("Staged source checksum mismatch")
    if (release / 'apps/api/app/services/application_installation.py').is_file():
        # Warm only immutable compiler/dependency caches while the old service
        # remains available. No business DB writes or application activation.
        guest_root = '/srv/studioos/releases/' + release_id
        preflight = (
            "import os,sys;from dotenv import load_dotenv;"
            "root=sys.argv[1];load_dotenv('/srv/studioos/config/runtime.env');"
            "os.environ.update(WORKSPACE_DIR=root,POLICY_PACKS_DIR=root+'/policy-packs',"
            "STUDIO_UI_BUILDER_DIR=root+'/tools/ui-builder');"
            "os.chdir(root);sys.path.insert(0,root+'/apps/api');"
            "from app.services.application_installation import prewarm;prewarm()")
        subprocess.run(['proot-distro', 'login', '--isolated', '--bind', str(APP) + ':/srv/studioos',
            'studioos', '--', '/srv/studioos/venv/bin/python', '-c', preflight, guest_root],
            check=True, timeout=600, capture_output=True)
    lock = APP / ".maintenance-lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        status("DEFERRED_MAINTENANCE", release_id=release_id)
        return
    drain = APP / "data/.update-drain"
    stopped = False
    backup_ready = False
    safe_to_resume = True
    journal = UPDATES / "in-progress.json"
    try:
        write_json(journal, {"previous": previous, "release_id": release_id, "backup_ready": False})
        drain.touch(mode=0o600)
        time.sleep(2)
        if busy():
            status("DEFERRED_BUSY", release_id=release_id)
            return
        status("UPDATING", release_id=release_id, previous=previous)
        control("down")
        stopped = True
        safe_to_resume = False
        backup = Path.home() / "router-data/backups/studioos/updates" / release_id
        backup.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in ("taxdesk.db", "studio_os.db"):
            with sqlite3.connect(APP / "data" / name) as source, sqlite3.connect(backup / name) as destination:
                source.backup(destination)
        write_json(backup / "rollback.json", {"previous": previous, "target": release_id})
        backup_ready = True
        write_json(journal, {"previous": previous, "release_id": release_id, "backup_ready": True})
        switch(release_id)
        control("up")
        if not healthy():
            raise RuntimeError("New release failed health checks")
        status("UPDATED", release_id=release_id, previous=previous, database_backup=str(backup))
        write_json(UPDATES / "last-success.json", {"release_id": release_id, "previous": previous})
        safe_to_resume = True
    except Exception:
        if stopped:
            control("down")
            if backup_ready:
                restore_databases(backup)
            switch(previous)
            control("up")
            rollback_healthy = healthy()
            write_json(failed, {"release_id": release_id, "previous": previous, "rollback_healthy": rollback_healthy})
            status("ROLLED_BACK" if rollback_healthy else "ROLLBACK_NEEDS_ATTENTION", release_id=release_id, previous=previous)
            safe_to_resume = rollback_healthy
        raise
    finally:
        if safe_to_resume:
            drain.unlink(missing_ok=True)
            lock.rmdir()
            journal.unlink(missing_ok=True)


def check():
    global _next_channel_check
    config = json.loads((UPDATES / "config.json").read_text())
    if not config.get("enabled", False):
        status("DISABLED")
        return
    local = UPDATES / "incoming"
    if (local / "update.json").is_file():
        current = json.loads((APP / "current/release.json").read_text())
        selected = (APP / "current").resolve().name
        hint = json.loads((local / "update.json").read_text())
        # This descriptor is only a cheap eligibility hint. An old inbox is
        # commonly retained after deployment; do not repeatedly hash and
        # decompress its entire archive on every idle poll. Every candidate
        # that can be applied still passes the complete validation below.
        if hint.get("built_at", "") > current.get("built_at", "") and hint.get("release_id") != selected:
            update = validate(local)
            # Validate reopens the descriptor. Recheck its result so a changed
            # inbox cannot use an earlier eligibility decision for promotion.
            if update and update["built_at"] > current.get("built_at", "") and update["release_id"] != selected:
                apply(local, update)
                return
    if time.monotonic() < _next_channel_check:
        return
    _next_channel_check = time.monotonic() + max(300, config.get("github_poll_seconds", 300))
    candidate = github_candidate(config)
    if candidate:
        update = validate(candidate)
        if update:
            apply(candidate, update)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    UPDATES.mkdir(parents=True, exist_ok=True)
    with (UPDATES / "check.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            try:
                recover_pending()
                check()
            except Exception as exc:
                # Never log token-bearing HTTP request objects or runtime.env.
                status("CHECK_FAILED", error_type=type(exc).__name__)
            if args.once:
                return
            time.sleep(60)


if __name__ == "__main__":
    main()
