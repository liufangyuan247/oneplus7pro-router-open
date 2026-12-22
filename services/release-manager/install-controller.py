#!/data/data/com.termux/files/usr/bin/python
"""Publish root-owned complete controller snapshots through one atomic pointer.

Only exact controller ingress files are managed. No applications are signalled;
unrelated helpers in bin/manager are preserved.
"""
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import uuid

ROOT = Path('/data/local/router-releases')
HOME = Path('/data/data/com.termux/files/home')
STAGE = HOME / '.stage/release-manager-controller'
PYTHON = '/data/data/com.termux/files/usr/bin/python'
RESCUE = Path('/data/adb/router-stack/recover-cpa.sh')
SERVICE_NAMES = ('rclone', 'qbittorrent', 'openlist', 'mihomo', 'cpa', 'cpa-usage-keeper',
                 'aria2', 'caddy', 'adguardhome', 'router-admin', 'samba', 'pairdrop', 'searxng', 'browser-mcp', 'studioos-updater')
FILES = {'release_services.py': 'manager/release_services.py',
         'application_import.py': 'manager/application_import.py',
         'app_runtime.py': 'manager/app_runtime.py',
         'state_approvals.py': 'manager/state_approvals.py',
         'preflight_services.py': 'manager/preflight_services.py',
         'browser_release.py': 'manager/browser_release.py',
         'release-cleanup.py': 'manager/release-cleanup.py',
         'migrate-service.py': 'manager/migrate-service.py',
         'validate-state-compatibility.py': 'manager/validate-state-compatibility.py',
         'retire-legacy.py': 'manager/retire-legacy.py',
         'router-release-runtime': 'bin/router-release-runtime',
         'router-release-sandbox': 'bin/router-release-sandbox',
         'release-manager.py': 'manager/release-manager.py',
         'router-release': 'bin/router-release',
         'recover-pending.sh': 'manager/recover-pending.sh',
         'recover-cpa.sh': 'manager/recover-cpa.sh'}
ID = re.compile(r'^[a-f0-9]{32}$')
SHA = re.compile(r'^[a-f0-9]{64}$')


def checksum(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''): digest.update(block)
    return digest.hexdigest()


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def owned_dir(path, owner, mode=0o755):
    path = Path(path)
    if path.is_symlink(): raise RuntimeError('Symbolic controller directory refused')
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.stat().st_uid != owner[0]: raise RuntimeError('Controller directory has unexpected owner')
    os.chmod(path, mode)


def atomic_bytes(path, data, owner, mode):
    path = Path(path)
    temporary = path.with_name(path.name + '.controller-new-' + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data); os.fchown(stream.fileno(), *owner); os.fchmod(stream.fileno(), mode)
        stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path); sync_dir(path.parent)


def atomic_json(path, data, owner):
    atomic_bytes(path, json.dumps(data, ensure_ascii=False, sort_keys=True).encode(), owner, 0o644)


def pointer(root, label, identity):
    if not ID.fullmatch(identity): raise RuntimeError('Invalid controller ID')
    temporary = root / ('.' + label + '-' + uuid.uuid4().hex)
    temporary.symlink_to('controller-releases/' + identity)
    os.replace(temporary, root / label); sync_dir(root)


def selected(root, label='controller-current'):
    path = root / label
    if not path.exists() and not path.is_symlink(): return None
    value = os.readlink(path); identity = value.removeprefix('controller-releases/')
    if not ID.fullmatch(identity) or value != 'controller-releases/' + identity:
        raise RuntimeError('Invalid controller pointer')
    return identity


def read_regular(path, *, directory_fd=None, maximum=256 * 1024**2):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
        os.close(fd); raise RuntimeError('Controller input is not a bounded regular file')
    return os.fdopen(fd, 'rb')


def mode_for(name):
    if name == 'recover-cpa.sh': return 0o700
    return 0o755 if FILES[name].startswith('bin/') else 0o644


def target_for(root, rescue, name):
    return rescue if name == 'recover-cpa.sh' else root / FILES[name]


def verify_snapshot(root, identity, owner):
    if not ID.fullmatch(identity): raise RuntimeError('Invalid sealed controller ID')
    folder = root / 'controller-releases' / identity
    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != owner[0]:
        raise RuntimeError('Controller snapshot is not protected')
    with read_regular(folder / 'controller.json', maximum=128 * 1024) as stream: manifest = json.load(stream)
    if manifest.get('id') != identity or manifest.get('schemaVersion') != 1:
        raise RuntimeError('Controller snapshot identity mismatch')
    files = manifest.get('files', {})
    if not files or not set(files).issubset(FILES): raise RuntimeError('Controller snapshot inventory invalid')
    # One historical complete inventory predates application source imports.
    # Accept that exact inventory for verification/rollback while every newly
    # published snapshot still has to contain the entire current FILES table.
    complete_inventories = (set(FILES), set(FILES) - {'application_import.py'})
    if manifest.get('kind') == 'release' and set(files) not in complete_inventories:
        raise RuntimeError('Incomplete controller release')
    expected_paths = {'controller.json'} | {FILES[name] for name in files}
    actual_paths = set()
    for path in folder.rglob('*'):
        if path.is_symlink(): raise RuntimeError('Symbolic controller snapshot member')
        if path.stat().st_uid != owner[0] or path.stat().st_mode & 0o022: raise RuntimeError('Unprotected controller snapshot member')
        if path.is_file(): actual_paths.add(path.relative_to(folder).as_posix())
        elif not path.is_dir(): raise RuntimeError('Nonregular controller snapshot member')
    if actual_paths != expected_paths: raise RuntimeError('Controller snapshot inventory changed')
    for name, expected in files.items():
        if not SHA.fullmatch(expected) or checksum(folder / FILES[name]) != expected:
            raise RuntimeError('Sealed controller checksum mismatch')
    return manifest


def seal_snapshot(root, sources, owner, kind, fault):
    identity = uuid.uuid4().hex; store = root / 'controller-releases'; owned_dir(store, owner)
    temporary = store / ('.prepare-' + identity); owned_dir(temporary, owner, 0o700)
    files = {}
    for name, stream, expected in sources:
        destination = temporary / FILES[name]; owned_dir(destination.parent, owner, 0o700)
        digest = hashlib.sha256()
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as out:
            copied = 0
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                copied += len(block)
                if copied > 256 * 1024**2: raise RuntimeError('Controller input grew beyond its size limit')
                digest.update(block); out.write(block)
            os.fchown(out.fileno(), *owner); os.fchmod(out.fileno(), mode_for(name))
            out.flush(); os.fsync(out.fileno())
        stream.close()
        if expected is not None and digest.hexdigest() != expected:
            raise RuntimeError('Controller input changed or checksum mismatch')
        files[name] = digest.hexdigest()
        if checksum(destination) != files[name]: raise RuntimeError('Controller root-copy checksum mismatch')
        fault('copied:' + name)
    if not files: return None
    manifest = {'schemaVersion': 1, 'id': identity, 'kind': kind, 'files': files,
                'createdAt': datetime.datetime.now(datetime.timezone.utc).isoformat()}
    atomic_json(temporary / 'controller.json', manifest, owner)
    for directory in sorted([p for p in temporary.rglob('*') if p.is_dir()], key=lambda p: len(p.parts), reverse=True):
        os.chmod(directory, 0o755); sync_dir(directory)
    os.chmod(temporary, 0o755); sync_dir(temporary)
    os.replace(temporary, store / identity); sync_dir(store)
    verify_snapshot(root, identity, owner); fault('sealed:' + kind)
    return identity


def expected_stage(stage_fd):
    with read_regular('controller-sha256.json', directory_fd=stage_fd, maximum=128 * 1024) as stream:
        expected = json.load(stream)
    if set(expected) != set(FILES) or any(not isinstance(value, str) or not SHA.fullmatch(value) for value in expected.values()):
        raise RuntimeError('Unexpected controller input inventory')
    return expected


def python_ingress(root, name, python):
    # Imports retain the same module object, __name__ and sys.modules entry.
    return ("# controller-ingress-v1\nimport os as _ce_os, sys as _ce_sys\nfrom pathlib import Path as _ce_Path\n"
            f"_ce_root = _ce_Path({str(root)!r})\n"
            "_ce_snapshot = getattr(_ce_sys, '_router_controller_snapshot', None)\n"
            "if _ce_snapshot is None:\n"
            "    _ce_relative = _ce_os.readlink(_ce_root / 'controller-current')\n"
            "    _ce_id = _ce_relative.removeprefix('controller-releases/')\n"
            "    if len(_ce_id) != 32 or any(c not in '0123456789abcdef' for c in _ce_id) or _ce_relative != 'controller-releases/' + _ce_id:\n"
            "        raise RuntimeError('Invalid controller pointer')\n"
            "    _ce_snapshot = _ce_root / _ce_relative\n"
            "    _ce_sys._router_controller_snapshot = _ce_snapshot\n"
            f"_ce_source = _ce_snapshot / {FILES[name]!r}\n"
            "if __name__ == '__main__':\n"
            f"    _ce_os.execv({python!r}, [{python!r}, '-I', '-B', str(_ce_source), *_ce_sys.argv[1:]])\n"
            "__file__ = str(_ce_source)\n"
            "exec(compile(_ce_source.read_bytes(), __file__, 'exec'), globals(), globals())\n").encode()


def shell_ingress(root, name):
    executable = 'exec /system/bin/sh ' if name.endswith('.sh') or name == 'router-release' else 'exec '
    return ("#!/system/bin/sh\n# controller-ingress-v1\nset -eu\n"
            "unset LD_PRELOAD LD_LIBRARY_PATH PYTHONHOME PYTHONPATH PYTHONSTARTUP PYTHONUSERBASE\n"
            "export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin\n"
            f"CONTROLLER_ROOT={shlex.quote(str(root))}\n"
            "CONTROLLER_SLOT=$(/system/bin/readlink \"$CONTROLLER_ROOT/controller-current\")\n"
            "case \"$CONTROLLER_SLOT\" in controller-releases/*) ;; *) exit 2 ;; esac\n"
            "CONTROLLER_ID=${CONTROLLER_SLOT#controller-releases/}\n"
            "case \"$CONTROLLER_ID\" in *[!a-f0-9]*|'') exit 2 ;; esac\n"
            "[ \"${#CONTROLLER_ID}\" -eq 32 ] || exit 2\n"
            + executable + f'"$CONTROLLER_ROOT/$CONTROLLER_SLOT/{FILES[name]}" "$@"\n').encode()


def ingress_bytes(root, name, python):
    return python_ingress(root, name, python) if name.endswith('.py') else shell_ingress(root, name)


def finish_journal(root, rescue, owner, python, fault):
    journal_path = root / 'controller-install.pending.json'
    with read_regular(journal_path, maximum=128 * 1024) as stream: journal = json.load(stream)
    if journal.get('schemaVersion') != 1 or journal.get('names') != list(FILES):
        raise RuntimeError('Controller install journal incompatible; snapshots preserved')
    old, new = journal.get('old'), journal['new']
    old_manifest = verify_snapshot(root, old, owner) if old else {'files': {}}
    verify_snapshot(root, new, owner)
    active = selected(root)
    if active is None: pointer(root, 'controller-current', old or new)
    elif active not in (old, new): raise RuntimeError('Controller pointer changed outside install transaction')
    fault('bootstrap-pointer')
    for name in FILES:
        target = target_for(root, rescue, name)
        if target.parent.is_relative_to(root): owned_dir(target.parent, owner)
        elif not target.parent.is_dir() or target.parent.is_symlink(): raise RuntimeError('Rescue parent unavailable')
        desired = ingress_bytes(root, name, python)
        if target.exists() or target.is_symlink():
            if target.is_symlink() or not target.is_file(): raise RuntimeError('Unexpected controller ingress type')
            actual = checksum(target)
            if actual == hashlib.sha256(desired).hexdigest():
                fault('entry:' + name); continue
            if actual != old_manifest['files'].get(name):
                raise RuntimeError('Controller ingress changed during bootstrap; file preserved')
        atomic_bytes(target, desired, owner, mode_for(name)); fault('entry:' + name)
    fault('before-activate')
    if old and old != new: pointer(root, 'controller-previous', old)
    pointer(root, 'controller-current', new); fault('activated')
    atomic_json(root / 'controller-status.json', {'schemaVersion': 1, 'current': new, 'previous': old,
                'installedAt': datetime.datetime.now(datetime.timezone.utc).isoformat()}, owner)
    os.replace(journal_path, root / 'controller-install.last.json'); sync_dir(root)
    return {'installed': True, 'servicesChanged': False, 'current': new, 'previous': old}


def metadata_alias(root, home, owner):
    for name in ('jobs', *SERVICE_NAMES): owned_dir(root / name, owner)
    alias = home / 'router-data/service-releases'
    if alias.is_symlink():
        if alias.resolve() != root.resolve(): raise RuntimeError('Unexpected release metadata alias')
    elif alias.exists(): raise RuntimeError('Metadata alias already occupied')
    else: alias.symlink_to(root)


def install_controller(root=ROOT, home=HOME, stage=STAGE, rescue=RESCUE, *, owner=(0, 0), python=PYTHON, fault=lambda _: None):
    root, home, stage, rescue = map(Path, (root, home, stage, rescue)); owned_dir(root, owner)
    with (root / 'transaction.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = root / 'controller-install.pending.json'
        if pending.exists():
            result = finish_journal(root, rescue, owner, python, fault)
            metadata_alias(root, home, owner)
            return dict(result, resumed=True)
        stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            expected = expected_stage(stage_fd); current = selected(root)
            if current:
                active = verify_snapshot(root, current, owner)
                correct_ingress = all(target_for(root, rescue, name).is_file() and not target_for(root, rescue, name).is_symlink()
                                      and checksum(target_for(root, rescue, name)) == hashlib.sha256(ingress_bytes(root, name, python)).hexdigest() for name in FILES)
                if active.get('kind') == 'release' and active['files'] == expected and correct_ingress:
                    return {'installed': True, 'alreadyInstalled': True, 'servicesChanged': False, 'current': current}
            new = seal_snapshot(root, ((name, read_regular(name, directory_fd=stage_fd), expected[name]) for name in FILES), owner, 'release', fault)
        finally: os.close(stage_fd)
        old = current
        if not old:
            existing = [name for name in FILES if target_for(root, rescue, name).exists()]
            if existing:
                legacy = seal_snapshot(root, ((name, read_regular(target_for(root, rescue, name)), None) for name in existing), owner, 'legacy', fault)
                if {'router-release', 'router-release-sandbox', 'release-manager.py'}.issubset(existing): old = legacy
        atomic_json(pending, {'schemaVersion': 1, 'old': old, 'new': new, 'names': list(FILES), 'phase': 'ingress'}, owner)
        fault('journal'); result = finish_journal(root, rescue, owner, python, fault)
        metadata_alias(root, home, owner)
        return result


if __name__ == '__main__':
    if os.geteuid() != 0: raise RuntimeError('root required')
    os.umask(0o077)
    print(json.dumps(install_controller()))
