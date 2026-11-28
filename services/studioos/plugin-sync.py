"""Native private plugin repository synchronization. No app credentials in Git.

Exports only DB-recorded source commits. Remote edits become unexecuted drafts;
all pushes are atomic fast-forwards. Stdlib only; no git hooks or plugin execution.
"""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

APP = Path.home() / 'router-apps/studioos'
ROOT = APP / 'data/plugin-sync'
CONFIG = APP / 'config/plugin-sync.json'
KEY = re.compile(r'[a-z][a-z0-9-]{1,79}')
SHA = re.compile(r'[a-f0-9]{40}')


def write_json(path, value):
    pending = path.with_suffix('.pending')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    pending.replace(path)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def snapshot_marker(snapshot):
    return fingerprint({key: {**{name: value for name, value in item.items() if name not in {'files', 'history'}},
                              'history': sorted(item['history'])} for key, item in snapshot.items()})


def local_revision_metadata(company_id):
    """Read only source pointers in one SQLite snapshot, without a guest boot.

    This is an unchanged-source shortcut, never an import/activation path. A
    missing/older schema requires the normal validating source bridge instead.
    """
    database = APP / 'data/taxdesk.db'
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            db.execute('BEGIN')
            rows = db.execute('''SELECT e.plugin_key, e.version, e.head_revision, e.active_revision,
                h.digest, json_extract(h.source, '$.commit'), json_extract(h.source, '$.source_digest'),
                a.digest, json_extract(a.source, '$.commit')
                FROM workbench_extensions e
                LEFT JOIN workbench_extension_revisions h ON h.extension_id=e.id AND h.number=e.head_revision
                LEFT JOIN workbench_extension_revisions a ON a.extension_id=e.id AND a.number=e.active_revision
                WHERE e.company_id=?''', (company_id,)).fetchall()
            histories = {}
            for key, commit in db.execute('''SELECT e.plugin_key, json_extract(r.source, '$.commit')
                    FROM workbench_extensions e JOIN workbench_extension_revisions r ON r.extension_id=e.id
                    WHERE e.company_id=? AND r.source IS NOT NULL''', (company_id,)):
                if not commit or not SHA.fullmatch(commit):
                    return None
                histories.setdefault(key, []).append(commit)
            result = {}
            for key, version, head, active, digest, commit, source_digest, active_digest, active_commit in rows:
                if not commit or not source_digest or (active and not active_commit):
                    return None
                result[key] = {'head_revision': head, 'head_commit': commit, 'head_digest': digest,
                    'source_digest': source_digest, 'active_revision': active, 'active_commit': active_commit,
                    'active_digest': active_digest, 'version': version, 'history': histories.get(key, [])}
            return result
    except sqlite3.Error:
        return None


def bridge(request):
    command = ['proot-distro', 'login', '--isolated', '--bind', str(APP) + ':/srv/studioos',
               'studioos', '--', '/srv/studioos/venv/bin/python', '/srv/studioos/plugin-bridge.py']
    result = subprocess.run(command, input=json.dumps(request), capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError('Maintenance bridge failed: ' + result.stderr[-1200:])
    return json.loads(result.stdout)


class Repository:
    def __init__(self, directory):
        self.path = directory / 'repository.git'
        config = APP / 'config'
        private = config / 'plugin-repository-ed25519'
        hosts = config / 'plugin-known-hosts'
        if not private.is_file() or private.stat().st_mode & 0o077 or not hosts.is_file():
            raise ValueError('Private deploy key (0600) and trusted known_hosts are required')
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith('GIT_') and key not in {'SSH_ASKPASS', 'SSH_ASKPASS_REQUIRE'}}
        self.env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
            GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='ssh:file',
            GIT_AUTHOR_NAME='StudioOS plugin sync', GIT_AUTHOR_EMAIL='plugin-sync@studioos.local',
            GIT_COMMITTER_NAME='StudioOS plugin sync', GIT_COMMITTER_EMAIL='plugin-sync@studioos.local',
            GIT_SSH_COMMAND=shlex.join(['ssh', '-F', '/dev/null', '-i', str(private),
                '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + str(hosts)]))
        if not self.path.exists():
            subprocess.run(['git', 'init', '--bare', str(self.path)], env=self.env,
                           check=True, capture_output=True, timeout=20)

    def git(self, *args, data=None, env=None):
        result = subprocess.run(['git', '--git-dir=' + str(self.path), '-c', 'core.hooksPath=/dev/null',
            '-c', 'core.fsmonitor=false', '-c', 'commit.gpgSign=false', *args],
            input=data, capture_output=True, env={**self.env, **(env or {})}, timeout=90)
        if result.returncode:
            raise ValueError('Git ' + args[0] + ' failed: ' + result.stderr.decode(errors='replace')[-1000:])
        return result.stdout

    def tree(self, commit):
        result = {}
        for item in self.git('ls-tree', '-r', '-z', commit).split(b'\0'):
            if not item:
                continue
            meta, path = item.split(b'\t', 1)
            mode, kind, sha = meta.decode().split()
            if mode != '100644' or kind != 'blob':
                raise ValueError('Remote repository may contain only ordinary source files')
            result[path.decode('utf-8')] = sha
            if len(result) > 5000:
                raise ValueError('Remote repository source tree too large')
        return result

    def files(self, tree, key):
        prefix = 'plugins/' + key + '/'
        entries = [(path[len(prefix):], sha) for path, sha in tree.items() if path.startswith(prefix)]
        if len(entries) > 256:
            raise ValueError('Remote plugin exceeds source limits')
        if not entries:
            return {}
        wanted = b''.join(sha.encode('ascii') + b'\n' for _, sha in entries)
        # Check all sizes before materializing untrusted bodies. One process per
        # batch instead of two subprocesses for every UI source file.
        checked = self.git('cat-file', '--batch-check=%(objectname) %(objecttype) %(objectsize)', data=wanted).splitlines()
        if len(checked) != len(entries):
            raise ValueError('Remote source object metadata is incomplete')
        sizes, total = [], 0
        for (_, sha), header in zip(entries, checked):
            parts = header.decode('ascii').split()
            if len(parts) != 3 or parts[:2] != [sha, 'blob']:
                raise ValueError('Remote source object is not a blob')
            size = int(parts[2])
            total += size
            if size < 0 or total > 16_000_000:
                raise ValueError('Remote plugin exceeds source limits')
            sizes.append(size)
        objects = self.git('cat-file', '--batch', data=wanted)
        result, offset = {}, 0
        for (path, sha), size in zip(entries, sizes):
            boundary = objects.find(b'\n', offset)
            if boundary < 0 or objects[offset:boundary] != f'{sha} blob {size}'.encode('ascii'):
                raise ValueError('Remote source object header is invalid')
            start = boundary + 1
            end = start + size
            if objects[end:end + 1] != b'\n':
                raise ValueError('Remote source object boundary is invalid')
            result[path] = objects[start:end].decode('utf-8')
            offset = end + 1
        if offset != len(objects):
            raise ValueError('Remote source objects contain extra bytes')
        return result

    def commit(self, files, parent, preserved, *, source_commits=()):
        # Keep immutable plugin history reachable through main, without exporting
        # one remote branch per plugin. Existing main always stays first parent.
        extra_parents = []
        if source_commits:
            independent = self.git('merge-base', '--independent', *sorted(set(source_commits))).decode().split()
            extra_parents = [sha for sha in independent if not parent or
                self.git('rev-list', '--max-count=1', sha, '--not', parent).strip()]
        with tempfile.TemporaryDirectory(dir=self.path.parent) as temporary:
            env = {'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
            self.git('read-tree', '--empty', env=env)
            entries = dict(preserved)
            for path, content in files.items():
                entries[path] = self.git('hash-object', '-w', '--stdin', data=content.encode()).decode().strip()
            listing = b''.join(f'100644 {sha}\t{path}'.encode() + b'\0' for path, sha in sorted(entries.items()))
            self.git('update-index', '-z', '--index-info', data=listing, env=env)
            tree = self.git('write-tree', env=env).decode().strip()
        if parent and not extra_parents and self.git('rev-parse', parent + '^{tree}').decode().strip() == tree:
            return parent
        parents = [part for sha in ([parent] if parent else []) + extra_parents for part in ('-p', sha)]
        return self.git('commit-tree', tree, *parents,
                        data=b'Synchronize committed StudioOS plugin sources\n').decode().strip()


def synchronize(config, directory, state):
    company_id = config['company_id']
    repository = config['repository']
    if not re.fullmatch(r'git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git', repository):
        raise ValueError('Only a fixed GitHub SSH repository is supported')
    repo = Repository(directory)
    refs = repo.git('ls-remote', '--heads', repository, 'refs/heads/main').decode().splitlines()
    remote = dict((line.split()[1], line.split()[0]) for line in refs)
    main = remote.get('refs/heads/main')
    if main and state.get('state') == 'SYNCED' and main == state.get('remote_commit'):
        metadata = local_revision_metadata(company_id)
        if metadata and snapshot_marker(metadata) == state.get('snapshot_fingerprint'):
            repo.git('cat-file', '-e', main + '^{commit}')
            return {**state, 'plugin_count': len(metadata)}
    snapshot = bridge({'action': 'snapshot'}).get(company_id)
    if not snapshot:
        raise ValueError('Configured company has no committed plugins')
    snapshot_fingerprint = snapshot_marker(snapshot)
    if (main and state.get('state') == 'SYNCED' and main == state.get('remote_commit')
            and snapshot_fingerprint == state.get('snapshot_fingerprint')):
        # The source bridge has freshly validated committed local sources; the
        # remote ref is freshly read. No changes need object export or rehashing.
        repo.git('cat-file', '-e', main + '^{commit}')
        return {**state, 'plugin_count': len(snapshot)}
    if main:
        repo.git('fetch', '--no-tags', repository, main)
    tree = repo.tree(main) if main else {}
    if any(path.startswith('plugins/') and len(path.split('/')) < 3 for path in tree):
        raise ValueError('Plugin files must live under plugins/<key>/')
    remote_keys = {path.split('/')[1] for path in tree if path.startswith('plugins/') and len(path.split('/')) > 2}
    if any(not KEY.fullmatch(key) for key in remote_keys):
        raise ValueError('Invalid remote plugin directory')
    baseline = state.get('baseline', {})
    conflicts, drafts = [], []
    for key in sorted(set(snapshot) | remote_keys | set(baseline)):
        local = snapshot.get(key)
        files = repo.files(tree, key)
        digest = fingerprint(files) if files else None
        local_digest = local['source_digest'] if local else None
        if not main or digest == local_digest:
            continue
        # No previous aggregate entry means this plugin is new locally.
        if not files and key not in baseline:
            continue
        if digest == baseline.get(key) and local_digest != baseline.get(key):
            continue  # Local-only change; safe to publish over unchanged remote.
        if not files:
            conflicts.append({'plugin_key': key, 'reason': 'Remote deletion requires explicit review'})
        elif local and (key not in baseline or local_digest != baseline[key]):
            conflicts.append({'plugin_key': key, 'reason': 'Both local and remote changed; no overwrite'})
        else:
            draft = bridge({'action': 'import', 'company_id': company_id, 'plugin_key': key,
                'expected_version': local['version'] if local else 0,
                'base_source_digest': local_digest, 'remote_commit': main, 'files': files})
            drafts.append({'plugin_key': key, **draft})
    if conflicts or drafts:
        return {**state, 'state': 'REVIEW_REQUIRED', 'remote_commit': main, 'conflicts': conflicts, 'drafts': drafts}
    source = APP / 'data/plugin-development' / company_id / 'repository.git'
    commits = sorted({sha for item in snapshot.values() for sha in item['history']})
    if any(not SHA.fullmatch(sha) for sha in commits):
        raise ValueError('Invalid DB-recorded source commit')
    if commits:
        repo.git('fetch', '--no-tags', str(source), *[sha + ':refs/recorded/' + sha for sha in commits])
    aggregate, lock = {}, {}
    for key, item in sorted(snapshot.items()):
        if not KEY.fullmatch(key):
            raise ValueError('Invalid local plugin key')
        aggregate.update({'plugins/' + key + '/' + path: body for path, body in item['files'].items()})
        lock[key] = {name: value for name, value in item.items() if name not in {'files', 'history'}}
    aggregate['plugins.lock.json'] = json.dumps({'spec_version': 'studio.plugin-lock/v1', 'plugins': lock},
                                               ensure_ascii=False, indent=2) + '\n'
    preserved = {path: sha for path, sha in tree.items()
                 if not path.startswith('plugins/') and path != 'plugins.lock.json'}
    legacy_readme = ('# StudioOS private plugin sources\n\n'
            'Edit plugins/<key>/ on main. Remote edits become review drafts in StudioOS.\n'
            'Commit, activate and grant in StudioOS to deploy. Git push never grants permissions.\n'
            'plugins/* branches preserve application source history; do not edit them directly.\n'
            'plugins.lock.json is generated deployment metadata. No business records or credentials.\n')
    if 'README.md' in preserved and repo.git('cat-file', 'blob', preserved['README.md']) == legacy_readme.encode():
        preserved.pop('README.md')
    if 'README.md' not in preserved:
        aggregate['README.md'] = ('# StudioOS private plugin sources\n\n'
            'Only main is synchronized. Edit plugin sources under plugins/<key>/.\n'
            'Remote edits become review drafts; commit, activate and grant in StudioOS to deploy.\n'
            'Immutable plugin source history is retained in main ancestry and local revision records.\n'
            'plugins.lock.json is generated deployment metadata. No business records or credentials.\n')
    commit = repo.commit(aggregate, main, preserved, source_commits=commits)
    repo.git('push', '--atomic', repository, commit + ':refs/heads/main')
    repo.git('update-ref', 'refs/cache/main', commit)
    return {'state': 'SYNCED', 'remote_commit': commit, 'plugin_count': len(snapshot),
            'baseline': {key: item['source_digest'] for key, item in snapshot.items()},
            'snapshot_fingerprint': snapshot_fingerprint}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / '.service-lock').open('w') as service_lock:
        fcntl.flock(service_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            directory = ROOT
            state = {}
            try:
                config = json.loads(CONFIG.read_text())
                from uuid import UUID
                company_id = str(UUID(config['company_id']))
                if company_id != config['company_id']:
                    raise ValueError('Invalid company UUID')
                directory = ROOT / company_id
                directory.mkdir(exist_ok=True)
                path = directory / 'status.json'
                state = json.loads(path.read_text()) if path.is_file() else {}
                if not config.get('enabled', True):
                    state = {**state, 'state': 'DISABLED'}
                else:
                    lock = APP / '.maintenance-lock'
                    try:
                        lock.mkdir(mode=0o700)
                    except FileExistsError:
                        state = {**state, 'state': 'DEFERRED_MAINTENANCE'}
                    else:
                        try:
                            state = synchronize(config, directory, state)
                        finally:
                            lock.rmdir()
            except Exception as exc:
                state = {**state, 'state': 'RETRY_PENDING', 'error': str(exc)[:1500]}
            state['checked_at'] = datetime.now(timezone.utc).isoformat()
            write_json(directory / 'status.json', state)
            print(json.dumps({key: value for key, value in state.items() if key != 'baseline'}), flush=True)
            if args.once:
                return
            time.sleep(60)


if __name__ == '__main__':
    main()
