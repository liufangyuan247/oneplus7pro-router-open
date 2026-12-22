#!/data/data/com.termux/files/usr/bin/python
"""Conservative release garbage collection; dry-run unless --apply is explicit.

Only fixed service release directories and identified preparation jobs are in
scope. Recovery kits, controller backups, .stage, persistent application data
and KMS are never traversed. The release transaction lock covers planning,
reference checks, quarantine and deletion. No service commands are executed.
"""
import argparse
import dataclasses
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
import uuid

ROOT = Path('/data/local/router-releases')
SERVICES = ('rclone', 'qbittorrent', 'openlist', 'mihomo', 'cpa', 'cpa-usage-keeper',
            'aria2', 'caddy', 'adguardhome', 'router-admin', 'samba', 'pairdrop',
            'searxng', 'browser-mcp', 'studioos-updater')
ID = re.compile(r'^[a-f0-9]{32}$')
SHA = re.compile(r'^[a-f0-9]{64}$')
DAY = 86400


class Unsafe(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Policy:
    keepNewestUnreferenced: int = 3
    releaseMinAgeDays: int = 30
    jobMinAgeDays: int = 14
    maxDeleteItems: int = 8
    maxDeleteBytes: int = 2 * 1024**3
    minIntervalHours: int = 24

    @classmethod
    def from_json(cls, value):
        if not isinstance(value, dict) or set(value) - {p.name for p in dataclasses.fields(cls)}:
            raise Unsafe('invalid cleanup policy fields')
        data = cls(**value)
        bounds = {'keepNewestUnreferenced': (3, 100), 'releaseMinAgeDays': (14, 3650),
                  'jobMinAgeDays': (7, 3650), 'maxDeleteItems': (1, 32),
                  'maxDeleteBytes': (64 * 1024**2, 8 * 1024**3), 'minIntervalHours': (6, 168)}
        for name, (low, high) in bounds.items():
            item = getattr(data, name)
            if type(item) is not int or not low <= item <= high:
                raise Unsafe('cleanup policy is outside conservative bounds: ' + name)
        return data


@dataclasses.dataclass(frozen=True)
class Candidate:
    kind: str
    service: str
    identity: str
    relative: str
    bytes: int
    newestMtime: float
    device: int
    inode: int


class Cleaner:
    def __init__(self, root=ROOT, *, require_root_owned=True, clock=time.time,
                 proc_root=Path('/proc'), mount_points=None):
        given = Path(root).absolute()
        if given.is_symlink():
            raise Unsafe('release root must not be a symbolic link')
        self.root = given.resolve(strict=True)
        self.require_root_owned = require_root_owned
        self.clock = clock
        self.proc = Path(proc_root)
        self.mounts = self._mount_points() if mount_points is None else list(mount_points)
        self.blocked = []
        self.protected = {name: set() for name in SERVICES}
        self.protected_jobs = set()
        self.protected_trash = set()
        self.blocked_services = set()
        self.pending_services = set()
        self.policy = Policy()
        self.namespace_inventory_failed = False
        self.namespace_count = 0

    def _mount_points(self):
        points = []
        try:
            lines = (self.proc / 'self/mountinfo').read_text(errors='replace').splitlines()
        except FileNotFoundError:
            if self.proc == Path('/proc'):
                raise Unsafe('mount inventory is unavailable')
            return points
        for line in lines:
            fields = line.split()
            if len(fields) < 5:
                raise Unsafe('invalid mount inventory')
            text = fields[4]
            for escaped, plain in ((r'\040', ' '), (r'\011', '\t'), (r'\012', '\n'), (r'\134', '\\')):
                text = text.replace(escaped, plain)
            points.append(Path(text))
        return points

    def _directory(self, path, *, root_owned=True):
        path = Path(path)
        try:
            relative = path.relative_to(self.root)
        except ValueError:
            raise Unsafe('path escaped the release store') from None
        current = self.root
        for part in [None, *relative.parts]:
            if part is not None:
                current /= part
            value = current.lstat()
            if not stat.S_ISDIR(value.st_mode):
                raise Unsafe('directory is missing or symbolic')
            if self.require_root_owned and (current != path or root_owned):
                if value.st_uid != 0 or value.st_mode & 0o022:
                    raise Unsafe('protected directory is writable or not root-owned')
        return value

    def _json(self, path, *, optional=False, max_bytes=128 * 1024):
        path = Path(path)
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        except FileNotFoundError:
            if optional:
                return None
            raise Unsafe('required metadata is missing') from None
        except OSError:
            raise Unsafe('metadata is inaccessible or symbolic') from None
        with os.fdopen(descriptor, 'rb') as stream:
            value = os.fstat(stream.fileno())
            if not stat.S_ISREG(value.st_mode) or value.st_size > max_bytes or value.st_nlink != 1:
                raise Unsafe('metadata is not a bounded regular file')
            if self.require_root_owned and (value.st_uid != 0 or value.st_mode & 0o022):
                raise Unsafe('metadata is writable or not root-owned')
            try:
                data = json.load(stream)
            except (ValueError, UnicodeError):
                raise Unsafe('metadata JSON is invalid') from None
            if not isinstance(data, dict):
                raise Unsafe('metadata must be an object')
            return data

    @staticmethod
    def _ids(value, depth=0):
        if depth > 32:
            raise Unsafe('metadata nesting is excessive')
        if isinstance(value, str):
            return {value} if ID.fullmatch(value) else set()
        if isinstance(value, dict):
            return set().union(*(Cleaner._ids(v, depth + 1) for v in value.values())) if value else set()
        if isinstance(value, list):
            return set().union(*(Cleaner._ids(v, depth + 1) for v in value)) if value else set()
        return set()

    def _block(self, relative, reason):
        self.blocked.append({'path': relative, 'reason': reason})

    def _references(self):
        for name in SERVICES:
            base = self.root / name
            if not base.exists() and not base.is_symlink():
                continue
            try:
                self._directory(base)
                self._directory(base / 'releases')
                if not (base / 'current').is_symlink():
                    raise Unsafe('service has no validated current pointer')
                for item in base.iterdir():
                    if not item.is_symlink():
                        continue
                    raw = os.readlink(item)
                    parts = Path(raw).parts
                    if len(parts) != 2 or parts[0] != 'releases' or not ID.fullmatch(parts[1]):
                        raise Unsafe('service pointer has an unexpected target')
                    self._directory(base / 'releases' / parts[1])
                    self._manifest(name, base / 'releases' / parts[1])
                    self.protected[name].add(parts[1])
                task = self._json(base / 'task.json', optional=True)
                if task is not None:
                    if type(task.get('running')) is not bool:
                        raise Unsafe('service task running state is invalid')
                    self.protected[name].update(self._ids(task))
                    self.protected_jobs.update(self._ids(task))
                    if task.get('running') is True:
                        raise Unsafe('service task is still marked running; recover it before cleanup')
                metadata = set(base.glob('*journal*.json'))
                if (base / 'pending.json').exists() or (base / 'pending.json').is_symlink():
                    metadata.add(base / 'pending.json')
                    self.pending_services.add(name)
                for path in metadata:
                    journal = self._json(path)
                    if not all(ID.fullmatch(str(journal.get(field, ''))) for field in ('old', 'new')):
                        raise Unsafe('recovery journal release references are invalid')
                    values = self._ids(journal)
                    self.protected[name].update(values)
                    self.protected_jobs.update(values)
            except (Unsafe, OSError) as error:
                self.blocked_services.add(name)
                self._block(name, str(error) if isinstance(error, Unsafe) else 'service metadata is inaccessible')
        # Pending recovery owns the entire service, not just old/new/selected.
        for name in self.pending_services:
            self._block(name, 'pending recovery is protected in full')

    def _process_references(self):
        """Read only symlink targets, avoiding this kernel's cmdline read race.

        Executables, cwd and inherited stdout/stderr protect both running slots
        and orphan preparers. Recent file changes also restart the age grace.
        """
        try:
            processes = list(self.proc.iterdir())
        except OSError:
            raise Unsafe('process inventory is unavailable') from None
        namespaces = {}
        for process in processes:
            if not process.name.isdecimal():
                continue
            for relative in ('exe', 'cwd', 'fd/1', 'fd/2'):
                try:
                    target = os.readlink(process / relative)
                except OSError:
                    continue
                try:
                    parts = Path(target.removesuffix(' (deleted)')).relative_to(self.root).parts
                except ValueError:
                    continue
                if len(parts) >= 3 and parts[0] in SERVICES and parts[1] == 'releases' and ID.fullmatch(parts[2]):
                    self.protected[parts[0]].add(parts[2])
                elif len(parts) >= 2 and parts[0] == 'jobs' and ID.fullmatch(parts[1]):
                    self.protected_jobs.add(parts[1])
                elif len(parts) >= 2 and parts[0] == '.cleanup-trash' and re.fullmatch('[a-f0-9]{32}\\.data', parts[1]):
                    self.protected_trash.add(parts[1][:-5])
            kind = self._process_kind(process)
            if kind in ('gone', 'inactive', 'kernel'):
                continue
            if kind != 'live':
                self.namespace_inventory_failed = True
                continue
            try:
                namespace = os.readlink(process / 'ns/mnt')
                if not re.fullmatch(r'mnt:\[[0-9]+\]', namespace):
                    raise Unsafe('mount namespace identity is invalid')
            except (Unsafe, OSError):
                # A process that exited during enumeration holds no userspace
                # mount references. Any still-live/unknown process is unsafe.
                if self._process_kind(process) not in ('gone', 'inactive', 'kernel'):
                    self.namespace_inventory_failed = True
                continue
            namespaces.setdefault(namespace, []).append(process)
        self.namespace_count = len(namespaces)
        for namespace, members in namespaces.items():
            inspected = False
            for process in members:
                try:
                    with (process / 'mountinfo').open('rb') as stream:
                        raw = stream.read(4 * 1024**2 + 1)
                    if len(raw) > 4 * 1024**2:
                        raise Unsafe('mount inventory exceeds the safety bound')
                    # Guard setns/exit races: inspect only the identity captured
                    # for this group, otherwise try another member of the ns.
                    if os.readlink(process / 'ns/mnt') != namespace:
                        continue
                    self._namespace_mount_roots(raw.decode(errors='replace'))
                    inspected = True
                    break
                except (Unsafe, OSError):
                    continue
            if not inspected:
                # Do not infer that an unreadable namespace has no bind mounts.
                # GC is optional: preserve every slot/job/trash item this run.
                self.namespace_inventory_failed = True
        if self.namespace_inventory_failed:
            self._block('process-namespaces', 'mount namespace inventory is incomplete; all cleanup is retained')

    @staticmethod
    def _process_kind(process):
        try:
            text = (process / 'stat').read_text(errors='replace')
        except FileNotFoundError:
            return 'gone' if not process.exists() else 'unknown'
        except OSError:
            return 'unknown'
        try:
            # /proc/PID/stat has a parenthesized comm that may contain spaces.
            fields = text.rsplit(')', 1)[1].split()
            state, flags = fields[0], int(fields[6])
        except (IndexError, ValueError):
            return 'unknown'
        if state in ('Z', 'X', 'x'):
            return 'inactive'
        if flags & 0x00200000:  # PF_KTHREAD; these have no userspace fs/mm.
            return 'kernel'
        return 'live'

    def _namespace_mount_roots(self, text):
        lines = text.splitlines()
        if not lines:
            raise Unsafe('live mount namespace has an empty inventory')
        protected = []
        for line in lines:
            fields = line.split()
            try:
                separator = fields.index('-')
            except ValueError:
                raise Unsafe('mount namespace inventory is malformed') from None
            if (separator < 6 or len(fields) < separator + 4 or
                    not fields[0].isdecimal() or not fields[1].isdecimal() or
                    not re.fullmatch(r'[0-9]+:[0-9]+', fields[2])):
                raise Unsafe('mount namespace inventory is malformed')
            source_root = fields[3]
            for escaped, plain in ((r'\040', ' '), (r'\011', '\t'), (r'\012', '\n'), (r'\134', '\\')):
                source_root = source_root.replace(escaped, plain)
            parts = Path(source_root).parts
            if not Path(source_root).is_absolute() or '..' in parts:
                raise Unsafe('mount namespace root is invalid')
            # The filesystem root field may omit the host mount point /data:
            # /local/router-releases/... and /data/local/router-releases/...
            # both refer to the same sealed release store. Target mountpoints
            # such as PREFIX/libexec do not expose that source via /proc/exe.
            for index, component in enumerate(parts):
                if component != 'router-releases':
                    continue
                tail = parts[index + 1:]
                if len(tail) >= 3 and tail[0] in SERVICES and tail[1] == 'releases':
                    if not ID.fullmatch(tail[2]):
                        raise Unsafe('bind mount release identity is invalid')
                    protected.append(('release', tail[0], tail[2]))
                elif len(tail) >= 2 and tail[0] == 'jobs':
                    if not ID.fullmatch(tail[1]):
                        raise Unsafe('bind mount job identity is invalid')
                    protected.append(('job', None, tail[1]))
                elif len(tail) >= 2 and tail[0] == '.cleanup-trash' and re.fullmatch('[a-f0-9]{32}\\.data', tail[1]):
                    protected.append(('trash', None, tail[1][:-5]))
        # Commit references only after the entire namespace parsed cleanly.
        for kind, service, identity in protected:
            if kind == 'release':
                self.protected[service].add(identity)
            elif kind == 'job':
                self.protected_jobs.add(identity)
            else:
                self.protected_trash.add(identity)

    def _tree(self, path, *, allow_links):
        root_stat = path.lstat()
        for mounted in self.mounts:
            if mounted == path or mounted.is_relative_to(path):
                raise Unsafe('candidate contains a mount point')
        total, newest, count = 0, root_stat.st_mtime, 0
        pending = [path]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += 1
                    if count > 100000:
                        raise Unsafe('candidate inventory exceeds the safety limit')
                    info = entry.stat(follow_symlinks=False)
                    newest = max(newest, info.st_mtime)
                    if info.st_dev != root_stat.st_dev:
                        raise Unsafe('candidate crosses a filesystem boundary')
                    if stat.S_ISLNK(info.st_mode):
                        if not allow_links:
                            raise Unsafe('sealed release contains a symbolic member')
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        total += info.st_size
                    else:
                        raise Unsafe('candidate contains a special file')
        return total, newest, root_stat.st_dev, root_stat.st_ino

    def _manifest(self, service, path):
        data = self._json(path / 'manifest.json', max_bytes=16 * 1024**2)
        if data.get('id') != path.name or data.get('service') != service or data.get('schemaVersion') != 1:
            raise Unsafe('release identity does not match its directory')
        files = data.get('files')
        if not isinstance(files, dict) or not files or 'run' not in files or data.get('binary') not in files:
            raise Unsafe('release inventory is invalid')
        for relative, checksum in files.items():
            if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or '..' in Path(relative).parts:
                raise Unsafe('release inventory escapes its directory')
            if not isinstance(checksum, str) or not SHA.fullmatch(checksum):
                raise Unsafe('release checksum metadata is invalid')
        return data

    def _release(self, service, path):
        self._directory(path)
        self._manifest(service, path)
        size, newest, device, inode = self._tree(path, allow_links=False)
        return Candidate('release', service, path.name, path.relative_to(self.root).as_posix(), size, newest, device, inode)

    def _job(self, path):
        self._directory(path, root_owned=False)
        request = self._json(path / 'request.json')
        name = request.get('service')
        if name not in SERVICES or request.get('id') != path.name:
            raise Unsafe('job identity is unknown or unsupported')
        if name in self.blocked_services or name in self.pending_services:
            raise Unsafe('job belongs to a service with protected recovery metadata')
        if path.name in self.protected_jobs or path.name in self.protected[name]:
            return None
        size, newest, device, inode = self._tree(path, allow_links=True)
        return Candidate('job', name, path.name, path.relative_to(self.root).as_posix(), size, newest, device, inode)

    def _plan(self, moment):
        result = []
        for name in SERVICES:
            if name in self.blocked_services or name in self.pending_services:
                continue
            releases = self.root / name / 'releases'
            if not releases.is_dir():
                continue
            unreferenced = []
            for path in releases.iterdir():
                if not ID.fullmatch(path.name):
                    self._block(name + '/releases/[unknown]', 'unknown release entry is retained')
                    continue
                if path.name in self.protected[name] or path.name in self.protected_jobs:
                    continue
                try:
                    unreferenced.append(self._release(name, path))
                except (Unsafe, OSError) as error:
                    self._block(path.relative_to(self.root).as_posix(), str(error) if isinstance(error, Unsafe) else 'release cannot be safely inventoried')
            unreferenced.sort(key=lambda c: (c.newestMtime, c.identity), reverse=True)
            for candidate in unreferenced[self.policy.keepNewestUnreferenced:]:
                if moment - candidate.newestMtime >= self.policy.releaseMinAgeDays * DAY:
                    result.append(candidate)
        jobs = self.root / 'jobs'
        if jobs.exists() or jobs.is_symlink():
            self._directory(jobs)
            for path in jobs.iterdir():
                if not ID.fullmatch(path.name):
                    self._block('jobs/[unknown]', 'unknown job entry is retained')
                    continue
                if path.name in self.protected_jobs:
                    continue
                try:
                    candidate = self._job(path)
                    if candidate and moment - candidate.newestMtime >= self.policy.jobMinAgeDays * DAY:
                        result.append(candidate)
                except (Unsafe, OSError) as error:
                    self._block(path.relative_to(self.root).as_posix(), str(error) if isinstance(error, Unsafe) else 'job cannot be safely inventoried')
        return sorted(result, key=lambda c: (c.newestMtime, c.relative))

    def _atomic_json(self, path, value):
        temporary = path.with_name(path.name + '.new-' + uuid.uuid4().hex)
        try:
            with temporary.open('x') as stream:
                os.chmod(temporary, 0o600 if path.parent.name == '.cleanup-trash' else 0o644)
                json.dump(value, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            self._sync(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _sync(path):
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _event(self, value):
        log = self.root / 'cleanup.private.jsonl'
        if log.exists() or log.is_symlink():
            info = log.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (self.require_root_owned and info.st_uid != 0):
                raise Unsafe('cleanup event log is not a safe regular file')
            if info.st_size >= 1024 * 1024:
                for suffix in ('.2', '.1'):
                    rotated = log.with_name(log.name + suffix)
                    if rotated.exists() or rotated.is_symlink():
                        info = rotated.lstat()
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (self.require_root_owned and info.st_uid != 0):
                            raise Unsafe('rotated cleanup log is not a protected regular file')
                second = log.with_name(log.name + '.2')
                if second.exists():
                    second.unlink()
                first = log.with_name(log.name + '.1')
                if first.exists():
                    first.replace(second)
                log.replace(first)
        descriptor = os.open(log, os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'a') as stream:
            os.chmod(log, 0o600)
            encoded = json.dumps(value, ensure_ascii=False)
            if len(encoded.encode()) > 64 * 1024:
                encoded = json.dumps({'event': value.get('event'), 'time': value.get('time'),
                                      'summaryOnly': True, 'blockedCount': len(value.get('blocked', [])),
                                      'deletedCount': value.get('deletedCount', 0)}, ensure_ascii=False)
            stream.write(encoded + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def _quarantine(self, candidate, trash):
        path = self.root / candidate.relative
        fresh = self._release(candidate.service, path) if candidate.kind == 'release' else self._job(path)
        if fresh != candidate:
            raise Unsafe('candidate changed after planning')
        identity = uuid.uuid4().hex
        data_path = trash / (identity + '.data')
        record = dataclasses.asdict(candidate)
        record.update(quarantineID=identity, quarantinedAt=self.clock())
        self._atomic_json(trash / (identity + '.json'), record)
        os.replace(path, data_path)
        self._sync(path.parent)
        self._sync(trash)
        return identity, record

    def _remove_trash(self, trash, identity, record):
        if identity in self.protected_trash:
            raise Unsafe('quarantine item is still used by a process')
        if record.get('quarantineID') != identity or record.get('service') not in SERVICES or not ID.fullmatch(str(record.get('identity', ''))):
            raise Unsafe('quarantine identity is invalid')
        service, item = record['service'], record['identity']
        if service in self.pending_services or service in self.blocked_services or item in self.protected_jobs or item in self.protected[service]:
            raise Unsafe('quarantine item became protected')
        expected = service + '/releases/' + item if record.get('kind') == 'release' else 'jobs/' + item if record.get('kind') == 'job' else None
        if record.get('relative') != expected:
            raise Unsafe('quarantine original path is invalid')
        data = trash / (identity + '.data')
        if not data.exists() and not data.is_symlink():
            # A crash before rename, or after deletion, leaves only this record.
            (trash / (identity + '.json')).unlink()
            self._sync(trash)
            return False
        value = self._directory(data, root_owned=False)
        if value.st_dev != record.get('device') or value.st_ino != record.get('inode'):
            raise Unsafe('quarantine inode changed')
        self._tree(data, allow_links=record['kind'] == 'job')
        if not shutil.rmtree.avoids_symlink_attacks:
            raise Unsafe('this Python lacks fd-safe recursive removal')
        shutil.rmtree(data)
        (trash / (identity + '.json')).unlink()
        self._sync(trash)
        return True

    def run(self, *, apply=False, scheduled=False):
        moment = self.clock()
        if not isinstance(moment, (int, float)) or not math.isfinite(moment):
            raise Unsafe('cleanup clock is invalid')
        self._directory(self.root)
        lock_path = self.root / 'transaction.lock'
        # Never create/replace the publisher's lock inode during cleanup.
        try:
            descriptor = os.open(lock_path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
        except OSError:
            return {'ok': False, 'skipped': 'transaction lock is unavailable', 'deleted': []}
        with os.fdopen(descriptor, 'r+') as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (self.require_root_owned and info.st_uid != 0):
                raise Unsafe('transaction lock is not a protected regular file')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {'ok': True, 'skipped': 'a release transaction owns the lock', 'deleted': []}
            self.policy = Policy.from_json(self._json(self.root / 'cleanup-policy.json', optional=True) or {})
            previous = self._json(self.root / 'cleanup-status.json', optional=True, max_bytes=16 * 1024**2)
            if previous:
                timestamp = previous.get('lastRunAt')
                if type(timestamp) not in (int, float) or not math.isfinite(timestamp):
                    raise Unsafe('cleanup status timestamp is invalid')
            if scheduled and previous and moment - previous['lastRunAt'] < self.policy.minIntervalHours * 3600:
                return {'ok': True, 'skipped': 'cleanup interval has not elapsed', 'deleted': []}
            self._references()
            self._process_references()
            plan = [] if self.namespace_inventory_failed else self._plan(moment)
            result = {'ok': not (self.blocked_services or self.pending_services or self.namespace_inventory_failed), 'dryRun': not apply, 'lastRunAt': moment,
                      'policy': dataclasses.asdict(self.policy), 'candidates': [dataclasses.asdict(c) for c in plan],
                      'deleted': [], 'retiredSidecars': [], 'blocked': self.blocked,
                      'protectedReleases': {name: sorted(ids) for name, ids in self.protected.items() if ids},
                      'protectedJobs': sorted(self.protected_jobs), 'bytesDeleted': 0,
                      'mountNamespaceCount': self.namespace_count, 'mountInventoryComplete': not self.namespace_inventory_failed}
            if self.namespace_inventory_failed:
                result['skipped'] = 'mount namespace inventory is incomplete; no deletion was attempted'
                if apply:
                    try:
                        self._event({'event': 'NAMESPACE_INVENTORY_INCOMPLETE', 'time': moment})
                        self._atomic_json(self.root / 'cleanup-status.json', result)
                    except (Unsafe, OSError):
                        result['reportError'] = 'cleanup safely skipped but audit persistence failed'
                return result
            if not apply:
                return result
            if not shutil.rmtree.avoids_symlink_attacks:
                raise Unsafe('this Python lacks fd-safe recursive removal')
            # Verify logging works before performing the first destructive step.
            self._event({'event': 'START', 'time': moment, 'candidateCount': len(plan)})
            trash = self.root / '.cleanup-trash'
            trash.mkdir(exist_ok=True, mode=0o700)
            self._directory(trash)
            if trash.stat().st_mode & 0o077:
                raise Unsafe('cleanup quarantine must be private')
            count = 0
            stopped_on_error = False
            for entry in trash.iterdir():
                match = re.fullmatch(r'([a-f0-9]{32})\.(json|data)', entry.name)
                if match is None or (match[2] == 'data' and not (trash / (match[1] + '.json')).is_file()):
                    result['ok'] = False
                    self._block('.cleanup-trash/[unknown]', 'unidentified quarantine content is retained')
                    stopped_on_error = True
            # Resume only sidecar-identified quarantines, never unknown contents.
            for sidecar in ([] if stopped_on_error else sorted(trash.glob('*.json'))):
                identity = sidecar.stem
                if not ID.fullmatch(identity):
                    self._block('.cleanup-trash', 'unknown quarantine metadata is retained')
                    continue
                try:
                    record = self._json(sidecar)
                    size = record.get('bytes')
                    if type(size) is not int or size < 0:
                        raise Unsafe('quarantine size is invalid')
                    if count >= self.policy.maxDeleteItems or result['bytesDeleted'] + size > self.policy.maxDeleteBytes:
                        continue
                    removed = self._remove_trash(trash, identity, record)
                    count += 1
                    if removed:
                        result['bytesDeleted'] += size
                        result['deleted'].append({'path': record['relative'], 'resumed': True})
                        self._event({'event': 'DELETED', 'time': self.clock(), 'path': record['relative'], 'bytes': size, 'resumed': True})
                    else:
                        result['retiredSidecars'].append(identity)
                except (Unsafe, OSError) as error:
                    result['ok'] = False
                    self._block('.cleanup-trash/' + identity, str(error) if isinstance(error, Unsafe) else 'quarantine removal failed')
                    stopped_on_error = True
                    break
            for candidate in ([] if stopped_on_error else plan):
                if count >= self.policy.maxDeleteItems:
                    break
                if result['bytesDeleted'] + candidate.bytes > self.policy.maxDeleteBytes:
                    self._block(candidate.relative, 'per-run byte budget would be exceeded')
                    continue
                try:
                    identity, record = self._quarantine(candidate, trash)
                    self._remove_trash(trash, identity, record)
                    count += 1
                    result['bytesDeleted'] += candidate.bytes
                    result['deleted'].append({'path': candidate.relative, 'resumed': False})
                    self._event({'event': 'DELETED', 'time': self.clock(), 'path': candidate.relative, 'bytes': candidate.bytes})
                except (Unsafe, OSError) as error:
                    result['ok'] = False
                    self._block(candidate.relative, str(error) if isinstance(error, Unsafe) else 'quarantine or removal failed')
                    break
            if self.blocked_services or self.pending_services:
                result['ok'] = False
            try:
                self._event({'event': 'FINISHED', 'time': self.clock(), 'ok': result['ok'], 'deletedCount': len(result['deleted']), 'blocked': self.blocked})
                self._atomic_json(self.root / 'cleanup-status.json', result)
            except (Unsafe, OSError):
                result['ok'] = False
                result['reportError'] = 'cleanup completed partially but final audit persistence failed'
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--apply', action='store_true', help='delete only eligible, unreferenced artifacts')
    action.add_argument('--dry-run', action='store_true', help='report only (the default)')
    parser.add_argument('--scheduled', action='store_true', help='respect the daily cleanup interval')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise Unsafe('protected cleanup must be invoked as root')
    os.umask(0o077)
    result = Cleaner().run(apply=args.apply, scheduled=args.scheduled)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (Unsafe, OSError, ValueError) as error:
        print(json.dumps({'ok': False, 'error': str(error), 'deleted': []}, ensure_ascii=False), flush=True)
        sys.exit(1)
