#!/data/data/com.termux/files/usr/bin/python
"""Journal and migrate one adopted service without a parent/worker rollback race.

The protected worker inherits the already-held transaction lock. Once launchers
have been journaled, only that worker or Android native recovery may change the
service state; interrupting this CLI never cancels or races their recovery.
"""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

ROOT = Path('/data/local/router-releases')
HOME = Path('/data/data/com.termux/files/home')
BASE = Path('/data/data/com.termux/files/usr')
PROC = Path('/proc')
MANAGER = Path(__file__).resolve().with_name('release-manager.py')
SAMBA_HELPER = Path('/data/adb/router-samba/samba-root.sh')
RUNTIME = ROOT / 'bin/router-release-runtime'
PROTECTED = {'kms', 'vlmcsd'}


def load_manager():
    # Resolve helper imports from the protected controller, not this deployer's
    # user-writable staging directory or an unrelated active application cwd.
    protected = str(MANAGER.parent)
    sys.path[:] = [protected, *(entry for entry in sys.path if entry != protected)]
    spec = importlib.util.spec_from_file_location('release_manager', MANAGER)
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)
    return manager


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def allowed_name(name, manager):
    if name in PROTECTED or name not in manager.SPECS or not re.fullmatch('[a-z][a-z0-9-]{0,63}', name):
        raise RuntimeError('Unsupported migration service')


def launcher_target(name, selector):
    if selector == 'run':
        return HOME / 'router-stack/services' / name / 'run'
    if selector == 'samba-helper' and name == 'samba':
        return SAMBA_HELPER
    raise RuntimeError('Unsupported migration launcher selector')


def replacement_groups(name, manager):
    """Return fixed literal alternatives; never accept paths/commands from CLI."""
    entry = str(ROOT / name / 'current/run')
    if name == 'samba':
        old = 'exec "$PREFIX/bin/smbd" --foreground --no-process-group --debug-stdout --configfile="$CONFIG"'
        new = 'exec ' + str(RUNTIME) + ' samba --foreground --no-process-group --debug-stdout --configfile="$CONFIG"'
        return [{'target': 'samba-helper', 'alternatives': [(old, new)], 'marker': str(RUNTIME) + ' samba'}]
    if name == 'mihomo':
        return [{'target': 'run', 'alternatives': [('CORE="$PREFIX/bin/mihomo"', 'CORE="' + entry + '"')], 'marker': entry}]
    if name == 'cpa':
        old = "exec '" + str(HOME / 'router-stack/services/cpa/start') + "'"
        return [{'target': 'run', 'alternatives': [(old, "export CPA_BINARY='" + entry + "'\n" + old)], 'marker': entry}]
    if manager.SPECS[name].get('appRuntime') or manager.SPECS[name].get('kind') in ('node', 'python'):
        # App wrappers force the sealed entrypoint; changing only an interpreter
        # would keep executing the mutable original JS/Python application.
        from app_runtime import migration_replacements
        groups = []
        for item in migration_replacements(name, entry):
            groups.append({'target': item['target'], 'alternatives': [(item['old'], item['new'])], 'marker': item['new']})
        if not groups:
            raise RuntimeError('Application migration has no fixed entrypoint plan')
        return groups
    binary = manager.SPECS[name]['binary']
    absolute = str(BASE / 'bin' / binary)
    alternatives = [(absolute, entry)]
    alternatives += [('"$PREFIX/bin/' + binary + '"', '"' + entry + '"'),
                     ('$PREFIX/bin/' + binary, entry)]
    return [{'target': 'run', 'alternatives': alternatives, 'marker': entry}]


def plan_launchers(name, manager):
    groups = replacement_groups(name, manager)
    by_target = {}
    states = []
    for group in groups:
        selector = group['target']
        path = launcher_target(name, selector)
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('Launcher must be a regular file')
        if selector not in by_target:
            original = path.read_bytes()
            details = path.stat()
            if stat.S_IMODE(details.st_mode) != 0o700:
                raise RuntimeError('Launcher must retain its admitted 0700 mode')
            by_target[selector] = {'target': selector, 'path': path, 'old': original, 'new': original,
                                   'uid': details.st_uid, 'gid': details.st_gid, 'mode': 0o700}
        item = by_target[selector]
        text = item['new'].decode('utf-8')
        if group['marker'] in text:
            states.append('migrated')
            continue
        # Alternatives overlap ($PREFIX unquoted is contained in its quoted
        # form), so choose the first exact one and never run multiple replaces.
        chosen = next(((old, new) for old, new in group['alternatives'] if text.count(old) == 1), None)
        if chosen is None:
            raise RuntimeError('Unexpected launcher layout; no launcher was changed')
        old, new = chosen
        item['new'] = text.replace(old, new, 1).encode('utf-8')
        states.append('original')
    if len(set(states)) > 1:
        raise RuntimeError('Partially migrated launchers require independent recovery first')
    return list(by_target.values()), all(state == 'migrated' for state in states)


def assert_running_original(name, manager, state, selected):
    expected = BASE / 'bin' / manager.SPECS[name]['binary']
    if sha256(expected.read_bytes()) != selected['files'].get(selected['binary']):
        raise RuntimeError('The original executable differs from the adopted baseline')
    pidfile = manager.SPECS[name].get('pidFile')
    if pidfile:
        pid = Path(pidfile).read_text().strip()
    else:
        match = re.search(r'\(pid (\d+)\)', state)
        if not match:
            raise RuntimeError('Cannot identify the running original service')
        pid = match[1]
    if not pid.isdecimal() or not os.path.samefile(PROC / pid / 'exe', expected):
        raise RuntimeError('The running service is not the adopted original executable')


def backup_and_journal(name, selected, plan, identity, manager):
    folder = ROOT / 'migration-backups' / name / identity
    folder.mkdir(parents=True, mode=0o700)
    folder.chmod(0o700)
    launchers = []
    for item in plan:
        backup = folder / (item['target'] + '.original')
        candidate = folder / (item['target'] + '.candidate')
        for path, contents in ((backup, item['old']), (candidate, item['new'])):
            with path.open('xb') as stream:
                os.chmod(path, 0o600)
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            os.chown(path, 0, 0)
        manager.command(['/system/bin/sh', '-n', candidate], timeout=10)
        launchers.append({'target': item['target'], 'backup': backup.relative_to(ROOT).as_posix(),
                          'sha256': sha256(item['old']), 'newSha256': sha256(item['new']),
                          'uid': item['uid'], 'gid': item['gid'], 'mode': item['mode']})
    for path in (folder, folder.parent, folder.parent.parent):
        fsync_directory(path)
    migration = {'schemaVersion': 1, 'id': identity, 'service': name, 'baseline': selected['id'],
                 'originalExecutable': str(BASE / 'bin' / manager.SPECS[name]['binary']),
                 'originalExecutableSha256': selected['files'][selected['binary']], 'launchers': launchers}
    manager.durable(ROOT / name / 'pending.json', {'service': name, 'old': selected['id'], 'new': selected['id'],
                                                  'phase': 'migration-prepared', 'migration': migration})
    manager.task_state(name, id=identity, action='migrate', phase='MIGRATING', running=True, ok=False,
                       message='已保存原启动方式，正在迁移到独立版本')
    return migration


def apply_launchers(plan, manager):
    for item in plan:
        target = item['path']
        if target.is_symlink() or target.read_bytes() != item['old']:
            raise RuntimeError('Launcher changed after migration planning')
        # A power loss can leave a prepared temporary next to the launcher.
        # A fresh fixed-parent name makes a safe retry independent of that file.
        temporary = target.with_name(target.name + '.new-release-migration-' + uuid.uuid4().hex)
        with temporary.open('xb') as stream:
            os.chmod(temporary, item['mode'])
            stream.write(item['new'])
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(temporary, item['uid'], item['gid'])
        manager.command(['/system/bin/restorecon', temporary], timeout=10)
        os.replace(temporary, target)
        fsync_directory(target.parent)
        manager.command(['/system/bin/restorecon', target], timeout=10)


def clear_recovered_migration(name):
    marker = ROOT / name / 'migration-state.json'
    if marker.exists():
        if marker.is_symlink():
            raise RuntimeError('Invalid migration result marker')
        marker.unlink()
        fsync_directory(marker.parent)


def wait_for_result(name, selected, plan, identity, manager, seconds):
    deadline = time.monotonic() + seconds
    last_phase = None
    while True:
        state = manager.status(name)
        task = state['task']
        phase = task.get('phase')
        if phase != last_phase:
            print(json.dumps({'service': name, 'phase': phase, 'running': bool(task.get('running'))}), flush=True)
            last_phase = phase
        if not task.get('running'):
            if task.get('ok') and phase in ('SUCCEEDED', 'RECOVERED'):
                if task.get('id') not in (None, identity):
                    raise RuntimeError('A different release task replaced the migration result; check status')
                for item in plan:
                    if item['path'].is_symlink() or item['path'].read_bytes() != item['new']:
                        raise RuntimeError('The selected launcher changed before final verification')
                manager.healthy(name, selected)
                clear_recovered_migration(name)
                return {'migrated': True, 'service': name, 'version': selected['version']}
            if task.get('migrationRolledBack') or phase == 'ROLLED_BACK':
                raise RuntimeError('迁移候选未就绪；独立恢复器已处理原启动方式，请查看该服务状态')
            pending = ROOT / name / 'pending.json'
            if pending.exists():
                record = json.loads(pending.read_text())
                if record.get('phase') == 'recovery-failed':
                    raise RuntimeError('本机恢复未通过就绪验证，已保留备份和恢复记录；禁止继续迁移其他服务')
            else:
                raise RuntimeError(task.get('message') or 'Migration did not complete')
        if time.monotonic() >= deadline:
            raise RuntimeError('迁移或本机恢复仍在进行；未取消任务，也未抢占恢复，请查看服务状态')
        time.sleep(.5)


def migrate_one(name, manager, wait_seconds=360):
    allowed_name(name, manager)
    if os.geteuid() != 0:
        raise RuntimeError('root required')
    os.umask(0o077)
    lock = (ROOT / 'transaction.lock').open('a+b')
    armed = False
    plan = selected = None
    identity = uuid.uuid4().hex
    expected_task = identity
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another service release is active; no launcher was changed') from None
        directory = HOME / 'router-stack/services' / name
        if (directory / 'down').exists():
            return {'skipped': True, 'service': name, 'reason': 'disabled service was preserved'}
        state = manager.command([BASE / 'bin/sv', 'status', directory], timeout=8, accepted=(0, 1))
        if not state.startswith('run:'):
            return {'skipped': True, 'service': name, 'reason': 'inactive service was preserved'}
        if (ROOT / name / 'pending.json').exists():
            raise RuntimeError('An unfinished transaction requires independent recovery first')
        manager.require_idle(name)
        selected = manager.manifest(name)
        if not selected:
            raise RuntimeError('Adopt the healthy baseline before migrating')
        manager.verify_release(ROOT / name / 'releases' / selected['id'], name)
        plan, already = plan_launchers(name, manager)
        if already:
            manager.healthy(name, selected)
            clear_recovered_migration(name)
            return {'alreadyMigrated': True, 'service': name, 'version': selected['version']}
        assert_running_original(name, manager, state, selected)
        migration = backup_and_journal(name, selected, plan, identity, manager)
        armed = True
        try:
            apply_launchers(plan, manager)
            result = manager.start('activate', name, inherited_lock=lock, request_extra={'migration': migration})
            expected_task = result['task']['id']
        except Exception as error:
            # The journal exists before any launcher mutation. Recovery owns
            # this failure too; the parent must never race an inherited worker.
            if (ROOT / name / 'pending.json').exists():
                # Syntax/launch errors can include source lines from a private
                # launcher. Keep details in the root-only backup directory.
                private_log = ROOT / 'migration-backups' / name / identity / 'controller-error.private.log'
                with private_log.open('ab') as stream:
                    os.chmod(private_log, 0o600)
                    stream.write((str(error) + '\n').encode('utf-8', errors='replace'))
                    stream.flush()
                    os.fsync(stream.fileno())
                manager.task_state(name, phase='RECOVERING', running=True, ok=False,
                                   message='迁移提交中断，等待本机恢复原启动方式')
            else:
                raise
    finally:
        # Popen(pass_fds) gives the same locked open file description to the
        # worker. Closing this parent's descriptor cannot unlock its worker.
        lock.close()
    if not armed:
        raise RuntimeError('Migration did not enter a durable transaction')
    return wait_for_result(name, selected, plan, expected_task, manager, wait_seconds)


def main():
    manager = load_manager()
    parser = argparse.ArgumentParser()
    parser.add_argument('service', choices=sorted(set(manager.SPECS) - PROTECTED))
    parser.add_argument('--wait-seconds', type=int, default=360)
    args = parser.parse_args()
    if not 30 <= args.wait_seconds <= 900:
        parser.error('--wait-seconds must be between 30 and 900')
    print(json.dumps(migrate_one(args.service, manager, args.wait_seconds)), flush=True)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('Migration watcher interrupted; the local release/recovery task was not cancelled', file=sys.stderr)
        raise SystemExit(130)
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), flush=True)
        raise SystemExit(1)
