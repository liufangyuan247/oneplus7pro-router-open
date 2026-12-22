#!/data/data/com.termux/files/usr/bin/python
"""Exercise state round trips in private copies, never on a running service.

Reports are evidence scoped to exact executable hashes. This tool intentionally
does not write the controller's state-compatibility.json or approve future builds.
Android root is required for isolated execution; fixture tests need neither root
nor the router. A failed namespace/filesystem isolation check fails closed.
"""
import argparse
import configparser
from contextlib import closing
import ctypes
import datetime
import errno
try:
    import fcntl
except ImportError:  # Offline fixture/schema tests can run on Windows.
    fcntl = None
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HOME = Path('/data/data/com.termux/files/home')
ROOT = Path('/data/local/router-releases')
STAGE = HOME / '.stage/state-compatibility'
SERVICES = ('openlist', 'qbittorrent', 'cpa', 'cpa-usage-keeper')
BINARIES = {'openlist': 'openlist', 'qbittorrent': 'qbittorrent-nox',
            'cpa': 'cli-proxy-api', 'cpa-usage-keeper': 'cpa-usage-keeper'}
VERSION_ARGS = {'openlist': ['version'], 'qbittorrent': ['--version'],
                'cpa': ['--version'], 'cpa-usage-keeper': ['--version']}
CLONE_NEWNS, CLONE_NEWNET, CLONE_NEWPID = 0x20000, 0x40000000, 0x20000000
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC, MS_REMOUNT, MS_BIND = 1, 2, 4, 8, 32, 4096
MS_REC, MS_PRIVATE = 16384, 1 << 18
LIBC = ctypes.CDLL(None, use_errno=True) if os.name == 'posix' else None
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
DEADLINE = None
KEEPER_DERIVED = ('error_events', 'usage_activity_stats', 'usage_latency_stats',
                  'usage_overview_hourly_stats', 'usage_overview_daily_stats', 'usage_aggregation_checkpoints')
STATE_HASH_TOOL = Path('/data/local/router-releases/tools/state-hash')
SHA3_SOURCE_SHA256 = '96dedceafa129936a0501f15ea3ac051b1ff91f544f8457c1905e8f8aae6ca2e'


def budget_check():
    if DEADLINE is not None and time.monotonic() > DEADLINE:
        raise RuntimeError('State validation exceeded its time budget; no compatibility approval')


class CapHeader(ctypes.Structure):
    _fields_ = [('version', ctypes.c_uint32), ('pid', ctypes.c_int32)]


class CapData(ctypes.Structure):
    _fields_ = [('effective', ctypes.c_uint32), ('permitted', ctypes.c_uint32), ('inheritable', ctypes.c_uint32)]


CapValues = CapData * 2


class SockFilter(ctypes.Structure):
    _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte), ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint32)]


class SockProgram(ctypes.Structure):
    _fields_ = [('length', ctypes.c_ushort), ('filter', ctypes.POINTER(SockFilter))]


def signal_filter(pid):
    """Deny signals to host peers when an Android kernel has no PID namespace."""
    instructions, labels, pending = [], {}, []
    def label(name): labels[name] = len(instructions)
    def load(offset): instructions.append([0x20, 0, 0, offset])
    def equal(value, target):
        pending.append((len(instructions), target)); instructions.append([0x15, 0, 0, value])
    def result(value): instructions.append([0x06, 0, 0, value])
    load(4); equal(0xc00000b7, 'architecture_ok'); result(0x50000 | errno.EPERM)
    label('architecture_ok'); load(0)
    equal(129, 'kill'); equal(130, 'tkill'); equal(131, 'tgkill')
    equal(138, 'tgkill'); equal(240, 'tgkill')  # queued signal APIs also have a tgid first argument
    equal(117, 'denied'); equal(270, 'denied'); equal(271, 'denied'); equal(438, 'denied')  # ptrace / cross-process memory / pidfd_getfd
    equal(424, 'denied')  # pidfd_send_signal, if a future kernel supports it
    result(0x7fff0000)
    label('kill'); load(24); equal(0, 'allowed')  # signal zero is a read-only existence check
    load(16); equal(pid, 'allowed'); equal(0, 'allowed'); equal((-pid) & 0xffffffff, 'allowed'); result(0x50000 | errno.EPERM)
    label('tkill'); load(16); equal(pid, 'allowed'); result(0x50000 | errno.EPERM)
    label('tgkill'); load(16); equal(pid, 'allowed'); result(0x50000 | errno.EPERM)
    label('allowed'); result(0x7fff0000)
    label('denied'); result(0x50000 | errno.EPERM)
    for index, target in pending:
        offset = labels[target] - index - 1
        if not 0 <= offset <= 255: raise RuntimeError('Invalid signal filter jump')
        instructions[index][1] = offset
    return instructions


def install_signal_filter():
    values = signal_filter(os.getpid())
    program = (SockFilter * len(values))(*(SockFilter(*row) for row in values))
    descriptor = SockProgram(len(values), program)
    _syscall('prctl', 22, 2, ctypes.byref(descriptor), 0, 0)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write_json(path, value):
    path = Path(path)
    with path.open('w', encoding='utf-8') as stream:
        os.chmod(path, 0o600)
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def sqlite_snapshot(source, target):
    """SQLite's backup API includes committed WAL data without modifying live DB."""
    source, target = Path(source), Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    before = (source.stat().st_ino, source.stat().st_size)
    connection = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=8)
    try:
        connection.execute('PRAGMA query_only=ON')
        # Pin one WAL read snapshot. Without an explicit read transaction a
        # busy collector can make backup restart after every commit forever.
        connection.execute('BEGIN')
        connection.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
        with closing(sqlite3.connect(target)) as output:
            output.set_progress_handler(lambda: int(DEADLINE is not None and time.monotonic() > DEADLINE), 10000)
            connection.backup(output, pages=256, sleep=.01, progress=lambda *_: budget_check())
            if output.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('State snapshot failed SQLite quick_check')
    finally:
        connection.close()
    os.chmod(target, 0o600)
    return {'sourceBytes': before[1], 'snapshotBytes': target.stat().st_size}


def fnv64(raw):
    value = 14695981039346656037
    for byte in raw: value = ((value ^ byte) * 1099511628211) & 0xffffffffffffffff
    return value


def bolt_meta(raw):
    if len(raw) < 80 or struct.unpack_from('<I', raw, 16)[0] != 0xed0cdaed:
        raise RuntimeError('Only recognized bbolt KV files accept lock-free fixture snapshots')
    page_size = struct.unpack_from('<I', raw, 24)[0]
    if page_size < 1024 or page_size > 65536 or page_size & (page_size - 1): raise RuntimeError('Invalid KV page size')
    choices = []
    for offset in (0, page_size):
        if offset + 80 > len(raw): continue
        meta = raw[offset+16:offset+80]
        magic, version, recorded_size = struct.unpack_from('<III', meta)
        checksum = struct.unpack_from('<Q', meta, 56)[0]
        if magic == 0xed0cdaed and version == 2 and recorded_size == page_size and checksum == fnv64(meta[:56]):
            root, sequence = struct.unpack_from('<QQ', meta, 16)
            choices.append((struct.unpack_from('<Q', meta, 48)[0], root, sequence))
    if not choices: raise RuntimeError('KV metadata checksums are invalid')
    transaction, root, sequence = max(choices)
    return page_size, transaction, root, sequence


def bolt_snapshot(source, target):
    """bbolt COW permits a copy only while both checked metadata pages stay stable."""
    source, target = Path(source), Path(target)
    if source.stat().st_size > 128 * 1024 * 1024: raise RuntimeError('KV snapshot exceeds its bounded budget')
    for _ in range(5):
        with source.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            raw = stream.read()
            page_size, transaction, _, _ = bolt_meta(raw)
            after = os.pread(stream.fileno(), page_size * 2, 0)
            end = os.fstat(stream.fileno())
            current = source.stat()
        if raw[:page_size*2] == after and stat.st_size == end.st_size == len(raw) and current.st_ino == stat.st_ino:
            target.write_bytes(raw); target.chmod(0o600)
            return {'snapshotBytes': len(raw), 'transaction': transaction, 'method': 'stable-bbolt-COW-metadata'}
        time.sleep(.05)
    raise RuntimeError('KV state changed during every snapshot attempt; retry when idle')


def bolt_fingerprint(path):
    raw = Path(path).read_bytes()
    page_size, _, root, root_sequence = bolt_meta(raw)
    visited = set()
    def page_entries(offset, inline_size=None):
        if offset in visited or offset < 0 or offset + 16 > len(raw): raise RuntimeError('Invalid KV page reference')
        visited.add(offset)
        flags, count, overflow = struct.unpack_from('<HHI', raw, offset + 8)
        end = offset + (inline_size if inline_size is not None else (overflow + 1) * page_size)
        if end > len(raw) or offset + 16 + count * 16 > end: raise RuntimeError('Invalid KV page bounds')
        if flags == 1:
            output = []
            for index in range(count):
                element = offset + 16 + index * 16
                pos, key_size, child = struct.unpack_from('<IIQ', raw, element)
                if element + pos + key_size > end: raise RuntimeError('Invalid KV branch')
                output.extend(page_entries(child * page_size))
            return output
        if flags != 2: raise RuntimeError('KV leaf or branch expected')
        result = []
        for index in range(count):
            element = offset + 16 + index * 16
            entry_flags, pos, key_size, value_size = struct.unpack_from('<IIII', raw, element)
            start = element + pos
            if start < offset + 16 + count * 16 or start + key_size + value_size > end: raise RuntimeError('Invalid KV value bounds')
            key, value_start = raw[start:start+key_size], start + key_size
            if entry_flags & 1:
                if value_size < 16: raise RuntimeError('Invalid KV bucket')
                child_root, sequence = struct.unpack_from('<QQ', raw, value_start)
                children = page_entries(child_root * page_size) if child_root else page_entries(value_start+16, value_size-16)
                value = b'bucket:' + str(sequence).encode() + b':' + digest_entries(children)
            else: value = b'value:' + raw[value_start:value_start+value_size]
            result.append((key, hashlib.sha256(value).digest()))
        return result
    def digest_entries(entries):
        digest = hashlib.sha256()
        for key, value in sorted(entries): digest.update(scalar_bytes(key)); digest.update(value)
        return digest.digest()
    entries = page_entries(root * page_size)
    return {'sequence': root_sequence, 'buckets': {hashlib.sha256(key).hexdigest(): value.hex() for key, value in entries}}


def scalar_bytes(value):
    if value is None: return b'n;'
    if isinstance(value, bytes): return b'b' + str(len(value)).encode() + b':' + value
    if isinstance(value, str):
        data = value.encode('utf-8', errors='surrogatepass')
        return b's' + str(len(data)).encode() + b':' + data
    if isinstance(value, (int, float)): return b'v' + repr(value).encode() + b';'
    raise RuntimeError('Unsupported SQLite scalar')


def sqlite_row_expression(columns):
    # Build the row frame in SQLite C instead of making dozens of Python
    # calls per event. HEX is lossless for embedded NUL/UTF-8/BLOB values;
    # real values use SQLite's 26-digit alternate formatter, and each field
    # carries its storage type so integers/text/blobs cannot collapse.
    fields = []
    for column in columns:
        name = quoted(column)
        fields.append("(CASE typeof(" + name + ") WHEN 'null' THEN 'null:' WHEN 'real' THEN 'real:' || printf('%!.26g'," + name + ") ELSE typeof(" + name + ") || ':' || hex(CAST(" + name + " AS BLOB)) END)")
    return 'CAST((' + " || '|' || ".join(fields) + ') AS BLOB)'


def state_hash_attestation():
    """Only the fixed, root-protected reviewed tool may run inside this verifier."""
    directory = STATE_HASH_TOOL
    # Android owns /data as system:system 0771. Trust only these fixed platform
    # identities there; never chmod OS ancestors to make the check pass. The
    # release root and every tool component remain root-owned and !022.
    platform_parents = {Path('/'): ((0, 0), 0o022),
                        Path('/data'): ((1000, 1000), 0o002),
                        Path('/data/local'): ((0, 0), 0o022)}
    for path in (*reversed(directory.parents), directory,
                 directory / 'attestation.json', directory / 'shathree.so'):
        metadata = path.lstat()
        if path in platform_parents:
            identity, writable_mask = platform_parents[path]
            trusted = (metadata.st_uid, metadata.st_gid) == identity and not metadata.st_mode & writable_mask
        else:
            trusted = metadata.st_uid == 0 and not metadata.st_mode & 0o022
        if stat.S_ISLNK(metadata.st_mode) or not trusted:
            raise RuntimeError('State hash tool path is not root-protected')
        if path in (directory / 'attestation.json', directory / 'shathree.so'):
            if not stat.S_ISREG(metadata.st_mode): raise RuntimeError('State hash tool must be a regular file')
        elif not stat.S_ISDIR(metadata.st_mode):
            raise RuntimeError('State hash tool parent must be a directory')
    evidence = read_json(directory / 'attestation.json')
    if (evidence.get('schemaVersion') != 1 or evidence.get('kind') != 'sqlite-state-hash-tool'
            or evidence.get('sourceSha256') != SHA3_SOURCE_SHA256
            or evidence.get('binary') != 'shathree.so' or evidence.get('architecture') != 'aarch64'
            or evidence.get('binarySha256') != sha(directory / 'shathree.so')):
        raise RuntimeError('State hash tool attestation does not match its reviewed source/binary')
    return evidence


def load_state_hash(connection):
    evidence = state_hash_attestation()
    try:
        connection.enable_load_extension(True)
        connection.load_extension(str(STATE_HASH_TOOL / 'shathree.so'))
    finally:
        # Even an unsuccessful load must not leave SQL extension loading enabled.
        connection.enable_load_extension(False)
    return evidence


def sqlite_native_query(table, columns, primary_key, where=''):
    # Use explicit original columns and the original primary key. The upstream
    # extension hashes SQL text as well as typed scalar bytes, so this exact
    # query must remain stable through additive migrations.
    return ('SELECT ' + ','.join(map(quoted, columns)) + ' FROM ' + quoted(table) + where
            + ' ORDER BY ' + ','.join(quoted(name) + ' COLLATE BINARY' for name in primary_key))


def sqlite_fingerprint(path, baseline=None, service=''):
    """Hash user data by original columns so additive migrations remain testable."""
    result = {}
    connection = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=8)
    try:
        connection.execute('PRAGMA query_only=ON')
        connection.set_progress_handler(lambda: int(DEADLINE is not None and time.monotonic() > DEADLINE), 10000)
        native = service == 'cpa-usage-keeper'
        if native: load_state_hash(connection)
        if connection.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('State DB integrity check failed')
        tables = [r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if baseline and not set(baseline).issubset(tables):
            raise RuntimeError('A prior state table disappeared')
        for table in (list(baseline) if baseline is not None else tables):
            if service == 'cpa-usage-keeper' and table in KEEPER_DERIVED: continue
            budget_check()
            info = list(connection.execute('PRAGMA table_info(' + quoted(table) + ')'))
            columns = [row[1] for row in info]
            if baseline is not None:
                selected = baseline[table]['columns']
                if not set(selected).issubset(columns): raise RuntimeError('A prior state column disappeared: ' + table)
            elif service == 'openlist' and table == 'x_storages':
                # Network status/timestamp naturally changes in a networkless fixture.
                selected = [c for c in columns if c not in ('status', 'modified')]
            elif service == 'openlist' and table == 'x_setting_items':
                selected = [c for c in ('key', 'value') if c in columns]
            else:
                selected = columns
            where = " WHERE key <> 'version'" if service == 'openlist' and table == 'x_setting_items' else ''
            primary_key = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
            # Nullable legacy compound/text PRIMARY KEYs can contain duplicate
            # NULL keys in SQLite. Keep the order-independent multiset there.
            unique_order = (all(r[3] for r in info if r[5])
                            or len(primary_key) == 1 and next(r[2].upper() for r in info if r[5]) == 'INTEGER')
            method = 'sha3-256-ordered-primary-key-v1' if native and primary_key and unique_order else 'sha256-typed-row-multiset-v2'
            if baseline is not None and baseline[table].get('method', method) != method:
                raise RuntimeError('A prior state fingerprint ordering disappeared: ' + table)
            if method == 'sha3-256-ordered-primary-key-v1':
                if baseline is not None and primary_key != baseline[table].get('primaryKey'):
                    raise RuntimeError('A prior state primary key changed: ' + table)
                query = sqlite_native_query(table, selected, primary_key, where)
                digest = connection.execute('SELECT lower(hex(sha3_query(?,256)))', (query,)).fetchone()[0]
                budget_check()
                count = connection.execute('SELECT count(*) FROM ' + quoted(table) + where).fetchone()[0]
                result[table] = {'columns': selected, 'rows': count, 'sha256': digest,
                                 'method': method, 'primaryKey': primary_key}
                continue
            sql = 'SELECT ' + sqlite_row_expression(selected) + ' FROM ' + quoted(table) + where
            count, total, exclusive = 0, 0, 0
            for (frame,) in connection.execute(sql):
                number = int.from_bytes(hashlib.sha256(frame).digest(), 'big')
                total = (total + number) & ((1 << 256) - 1)
                exclusive ^= number
                count += 1
                if count % 256 == 0: budget_check()
            # A row multiset digest avoids sorting multi-GB event payloads and
            # remains stable across VACUUM, index changes and additive schemas.
            combined = hashlib.sha256(str(count).encode() + total.to_bytes(32, 'big') + exclusive.to_bytes(32, 'big')).hexdigest()
            result[table] = {'columns': selected, 'rows': count, 'sha256': combined, 'method': method}
    finally:
        connection.close()
    return result


def compare_fingerprints(before, after, ignored=()):
    changed = []
    for table, expected in before.items():
        if table in ignored: continue
        actual = after.get(table)
        if actual is None or expected['columns'] != actual['columns'] or expected['rows'] != actual['rows'] or expected['sha256'] != actual['sha256']:
            changed.append(table)
    return changed


def file_fingerprint(folder, excluded=()):
    return {p.relative_to(folder).as_posix(): sha(p) for p in sorted(Path(folder).rglob('*'))
            if p.is_file() and p.name not in excluded}


def setting_flags(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        return {key: flag for key, flag in connection.execute('SELECT key,flag FROM x_setting_items')}


def bdecode(raw):
    if len(raw) > 64 * 1024 * 1024: raise RuntimeError('Resume metadata is too large')
    cursor = 0
    def parse(depth=0):
        nonlocal cursor
        if depth > 48 or cursor >= len(raw): raise RuntimeError('Invalid resume metadata')
        kind = raw[cursor:cursor+1]
        if kind == b'i':
            end = raw.find(b'e', cursor + 1)
            if end < 0 or end - cursor > 24: raise RuntimeError('Invalid resume integer')
            value = int(raw[cursor+1:end]); cursor = end + 1
            return value
        if kind in (b'd', b'l'):
            cursor += 1; value = {} if kind == b'd' else []
            while cursor < len(raw) and raw[cursor:cursor+1] != b'e':
                item = parse(depth+1)
                if kind == b'd':
                    if not isinstance(item, bytes) or item in value: raise RuntimeError('Invalid resume key')
                    value[item] = parse(depth+1)
                else: value.append(item)
            if cursor >= len(raw): raise RuntimeError('Invalid resume collection')
            cursor += 1; return value
        if b'0' <= kind <= b'9':
            end = raw.find(b':', cursor)
            if end < 0 or end - cursor > 10: raise RuntimeError('Invalid resume string')
            length = int(raw[cursor:end]); cursor = end + 1
            if cursor + length > len(raw): raise RuntimeError('Truncated resume metadata')
            value = raw[cursor:cursor+length]; cursor += length
            return value
        raise RuntimeError('Invalid resume type')
    value = parse()
    if cursor != len(raw): raise RuntimeError('Trailing resume metadata')
    return value


def bencode(value):
    if isinstance(value, bytes): return str(len(value)).encode() + b':' + value
    if isinstance(value, int): return b'i' + str(value).encode() + b'e'
    if isinstance(value, list): return b'l' + b''.join(bencode(x) for x in value) + b'e'
    if isinstance(value, dict): return b'd' + b''.join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b'e'
    raise RuntimeError('Unsupported resume value')


def torrent_fingerprint(state, baseline=None):
    folder = state / 'qBittorrent/data/BT_backup'
    resumes = {}
    protected = (b'info-hash', b'info-hash2', b'pieces', b'have_pieces', b'file_priority', b'file priorities',
                 b'piece_priority', b'total_downloaded', b'total_uploaded', b'paused', b'auto_managed')
    for path in sorted(folder.glob('*.fastresume')):
        data = bdecode(path.read_bytes())
        keys = baseline['tasks'].get(path.name, {}).keys() if baseline is not None else [k.decode() for k in protected if k in data]
        resumes[path.name] = {key: hashlib.sha256(bencode(data[key.encode()])).hexdigest() if key.encode() in data else 'missing' for key in keys}
    torrents = {p.name: sha(p) for p in folder.glob('*.torrent')}
    return {'tasks': resumes, 'torrentFiles': torrents}


def _syscall(name, *args):
    if LIBC is None: raise RuntimeError('Linux namespaces are required')
    if getattr(LIBC, name)(*args) != 0:
        error = ctypes.get_errno()
        raise OSError(error, name + ': ' + os.strerror(error))


def _mount(source, target, kind=None, flags=0):
    encode = lambda p: os.fsencode(str(p)) if p is not None else None
    _syscall('mount', ctypes.c_char_p(encode(source)), ctypes.c_char_p(encode(target)),
             ctypes.c_char_p(encode(kind)), ctypes.c_ulong(flags), ctypes.c_void_p())


def _bind_readonly(source, target):
    _mount(source, target, flags=MS_BIND | MS_REC)
    _mount(None, target, flags=MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID)


def _drop_privileges(uid):
    _syscall('prctl', 28, 15, 0, 0, 0)  # locked NOROOT / NO_SETUID_FIXUP
    for capability in range(64):
        result = LIBC.prctl(24, capability, 0, 0, 0)
        if result and ctypes.get_errno() != errno.EINVAL: raise OSError(ctypes.get_errno(), 'drop capability')
    os.setgroups([3003]); os.setgid(uid); os.setuid(uid)
    header, values = CapHeader(0x20080522, 0), CapValues()
    _syscall('capset', ctypes.byref(header), ctypes.byref(values))
    _syscall('prctl', 38, 1, 0, 0, 0)
    install_signal_filter()


class IsolatedProcess:
    """Private mounts/network/chroot plus PID namespace when the kernel has it.

    The fallback exposes only the child's own read-only proc view, whose root
    and cwd are verified as the private chroot. Android system files are read
    only; live HOME, USB volumes, other PIDs, service sockets and live app data
    are absent. Candidates run without root/capabilities and cannot signal or
    trace host peers, even on kernels without CONFIG_PID_NS.
    """
    def __init__(self, rootfs, command, log, uid, env=None):
        self.rootfs, self.command, self.log, self.uid = Path(rootfs), command, Path(log), uid
        self.env = dict(HOME='/home', TMPDIR='/tmp', PATH='/system/bin', GOMAXPROCS='1',
                        QT_QPA_PLATFORM='offscreen', NO_PROXY='*', no_proxy='*')
        self.env.update(env or {})
        self.process = None
        self.pid_namespace = Path('/proc/self/ns/pid').exists()

    def _before_exec(self):
        try:
            self._isolate_before_exec()
        except BaseException as error:
            os.write(2, ('FIXTURE_ISOLATION_FAILED: ' + str(error) + '\n').encode(errors='replace'))
            raise

    def _isolate_before_exec(self):
        Path('/proc/self/oom_score_adj').write_text('500\n')
        _syscall('unshare', CLONE_NEWNS | CLONE_NEWNET)
        _mount(None, '/', flags=MS_REC | MS_PRIVATE)
        for folder in ('system', 'apex', 'vendor'):
            _bind_readonly('/' + folder, self.rootfs / folder)
        for device in ('null', 'zero', 'random', 'urandom'):
            _bind_readonly('/dev/' + device, self.rootfs / 'dev' / device)
        if self.pid_namespace:
            _mount('proc', self.rootfs / 'proc', 'proc', MS_NOSUID | MS_NODEV | MS_NOEXEC)
        else:
            # Bind only this child's live proc directory. Its root/cwd magic
            # links update to the private chroot before exec, and close_fds
            # removes all non-stdio host descriptors. No other PID is exposed.
            _bind_readonly('/proc/self', self.rootfs / 'proc/self')
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            fcntl.ioctl(control.fileno(), 0x8914, struct.pack('16sH14s', b'lo', 0x49, b''))
        os.chroot(self.rootfs); os.chdir('/')
        _drop_privileges(self.uid)

    def start(self):
        if os.geteuid() != 0: raise RuntimeError('Root is required for the fixture sandbox')
        if not self.pid_namespace:
            # Android kernels without CONFIG_PID_NS cannot expose a private
            # procfs. Supply only a regular-file stub for loader self discovery;
            # never bind the host procfs or its process-root/fd magic links.
            own = self.rootfs / 'proc/self'
            own.mkdir(exist_ok=True, mode=0o755); own.chmod(0o755)
            executable = own / 'exe'
            if executable.is_symlink(): executable.unlink()
            executable.symlink_to(self.command[0])
            for name in ('meminfo', 'cpuinfo'):
                p = self.rootfs / 'proc' / name
                p.write_bytes(Path('/proc', name).read_bytes()); p.chmod(0o444)
        pid_namespace = os.open('/proc/self/ns/pid', os.O_RDONLY) if self.pid_namespace else None
        try:
            if self.pid_namespace: _syscall('unshare', CLONE_NEWPID)
            with self.log.open('wb') as log:
                os.chmod(self.log, 0o600)
                self.process = subprocess.Popen(self.command, env=self.env, stdin=subprocess.DEVNULL,
                                                stdout=log, stderr=log, preexec_fn=self._before_exec,
                                                close_fds=True, start_new_session=True)
        finally:
            if self.pid_namespace:
                _syscall('setns', pid_namespace, CLONE_NEWPID)
                os.close(pid_namespace)
        return self

    def get(self, path, port, headers=None, data=None):
        if self.process.poll() is not None: raise RuntimeError('Fixture candidate exited before readiness')
        original = os.open('/proc/self/ns/net', os.O_RDONLY)
        selected = os.open('/proc/' + str(self.process.pid) + '/ns/net', os.O_RDONLY)
        try:
            _syscall('setns', selected, CLONE_NEWNET)
            origin = 'http://127.0.0.1:' + str(port)
            request_headers = {'Referer': origin + '/', 'Origin': origin}
            request_headers.update(headers or {})
            request = urllib.request.Request(origin + path, headers=request_headers, data=data)
            with HTTP.open(request, timeout=2) as response:
                return response.status, response.read(1024 * 1024)
        finally:
            _syscall('setns', original, CLONE_NEWNET)
            os.close(selected); os.close(original)

    def isolation_evidence(self):
        pid = self.process.pid
        status = {}
        for line in Path('/proc/' + str(pid) + '/status').read_text().splitlines():
            if ':' in line:
                key, value = line.split(':', 1); status[key] = value.strip()
        if set(status.get('Uid', '').split()) != {str(self.uid)}:
            raise RuntimeError('Candidate did not retain the unprivileged UID')
        if any(int(status.get(key, '1'), 16) != 0 for key in ('CapEff', 'CapPrm', 'CapBnd')) or status.get('NoNewPrivs') != '1':
            raise RuntimeError('Candidate retained privileges')
        resident_kb = int(status.get('VmRSS', '0 kB').split()[0])
        if resident_kb > 384 * 1024: raise RuntimeError('Fixture memory budget exceeded')
        for kind in ('net', 'mnt'):
            if os.stat('/proc/' + str(pid) + '/ns/' + kind).st_ino == os.stat('/proc/self/ns/' + kind).st_ino:
                raise RuntimeError('Candidate shares the host ' + kind + ' namespace')
        if not os.path.samefile('/proc/' + str(pid) + '/root', self.rootfs):
            raise RuntimeError('Candidate is not using the private root filesystem')
        if not self.pid_namespace:
            exposed = Path('/proc/' + str(pid) + '/root/proc/self/root')
            if not os.path.samefile(exposed, self.rootfs): raise RuntimeError('Fixture self procfs exposes a host root')
        expected = '/proc/' + str(pid) + '/root' + self.command[0]
        if not os.path.samefile('/proc/' + str(pid) + '/exe', expected):
            raise RuntimeError('Candidate is not executing the selected artifact')
        if status.get('Seccomp') != '2': raise RuntimeError('Candidate host-signal filter is unavailable')
        return {'uid': self.uid, 'effectiveCapabilities': 0, 'noNewPrivileges': True,
                'privateNetworkVerified': True, 'privateMountsVerified': True, 'privateRootVerified': True,
                'hostSignalFilter': True, 'residentKiB': resident_kb}

    def stop(self):
        if self.process is None: return
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try: self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL); self.process.wait(timeout=8)
        else:
            self.process.wait()


def make_rootfs(path, uid):
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    for name in ('system', 'apex', 'vendor', 'dev', 'proc', 'home', 'tmp', 'state'):
        p = path / name; p.mkdir(mode=0o755)
        p.chmod(0o755)
        if name in ('home', 'tmp', 'state'): os.chown(p, uid, uid); p.chmod(0o700)
    for name in ('null', 'zero', 'random', 'urandom'):
        (path / 'dev' / name).touch(mode=0o644)


def private_chown(path, uid):
    for p in [Path(path), *Path(path).rglob('*')]:
        if p.is_symlink(): raise RuntimeError('State snapshots may not contain links')
        os.chown(p, uid, uid)
        p.chmod(0o700 if p.is_dir() else 0o600)


def copy_profile_files(source, target):
    skipped = 0
    def ignore(directory, names):
        nonlocal skipped
        excluded = []
        for name in names:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if name == 'ipc-socket' or name.endswith(('.lock', '.pid')) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                excluded.append(name); skipped += 1
        return excluded
    shutil.copytree(source, target, ignore=ignore)
    return skipped


def add_synthetic_paused_torrent(process, port):
    payload = b'test'
    torrent = bencode({b'announce': b'http://127.0.0.1:9/announce', b'info': {
        b'name': b'compatibility-probe.bin', b'length': len(payload), b'piece length': 16384,
        b'pieces': hashlib.sha1(payload).digest(), b'private': 1}})
    boundary = 'compatibility-fixture-' + uuid.uuid4().hex
    fields = {'savepath': '/state/payload', 'paused': 'true', 'stopped': 'true', 'autoTMM': 'false', 'skip_checking': 'true'}
    data = bytearray()
    for key, value in fields.items():
        data.extend(('--' + boundary + '\r\nContent-Disposition: form-data; name="' + key + '"\r\n\r\n' + value + '\r\n').encode())
    data.extend(('--' + boundary + '\r\nContent-Disposition: form-data; name="torrents"; filename="compatibility-probe.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n').encode())
    data.extend(torrent); data.extend(('\r\n--' + boundary + '--\r\n').encode())
    status, body = process.get('/api/v2/torrents/add', port,
                               {'Content-Type': 'multipart/form-data; boundary=' + boundary}, bytes(data))
    # New qBittorrent versions return a structured per-file result; older ones
    # return "Ok.". The authoritative check is the paused torrent in the API.
    if status != 200 or body.strip() in (b'Fails.', b'Forbidden'):
        diagnostic = body.strip().decode(errors='replace') if body.strip() in (b'Ok.', b'Fails.', b'Forbidden') else 'unexpected response of ' + str(len(body)) + ' bytes'
        raise RuntimeError('Synthetic paused torrent fixture was rejected: HTTP ' + str(status) + '; ' + diagnostic)
    for _ in range(40):
        _, body = process.get('/api/v2/torrents/info', port)
        tasks = json.loads(body)
        if len(tasks) == 1 and tasks[0].get('state') in ('stoppedDL', 'stoppedUP', 'pausedDL', 'pausedUP'):
            return
        time.sleep(.1)
    raise RuntimeError('Synthetic torrent fixture did not remain paused')


def cpa_fixture_config(text, port):
    try:
        import yaml
    except ImportError as error:
        raise RuntimeError('CPA fixtures require PyYAML in the private verifier directory, never a global package update') from error
    config = yaml.safe_load(text)
    if not isinstance(config, dict): raise RuntimeError('Invalid CPA configuration document')
    if 'config-version' in config:
        config.setdefault('server', {}).update(host='127.0.0.1', port=port)
        config['server'].setdefault('tls', {})['enable'] = False
        config.setdefault('oauth', {})['auth-dir'] = '/state/auth'
        logs = config.setdefault('observability', {}).setdefault('logs', {})
        logs.update({'logging-to-file': False, 'request-log': False})
        config['observability'].setdefault('pprof', {})['enable'] = False
        config.setdefault('plugins', {}).update(enabled=False, dir='/state/plugins')
        config.setdefault('management', {}).update({'disable-control-panel': True, 'disable-auto-update-panel': True})
    else:
        config.update({'auth-dir': '/state/auth', 'port': port, 'host': '127.0.0.1',
                       'logging-to-file': False, 'request-log': False})
        config.setdefault('tls', {})['enable'] = False
        config.setdefault('remote-management', {}).update({'disable-control-panel': True, 'disable-auto-update-panel': True})
    return yaml.safe_dump(config, allow_unicode=True, sort_keys=False)


def prepare_state(service, state, port):
    source = HOME / 'router-data' / service
    if service == 'openlist':
        info = sqlite_snapshot(source / 'data.db', state / 'data.db')
        config = read_json(source / 'config.json')
        if config['database'].get('type') != 'sqlite3': raise RuntimeError('Only SQLite OpenList state is supported')
        config['database']['db_file'] = '/state/data.db'
        config['scheme'].update(address='127.0.0.1', http_port=port, https_port=-1, force_https=False, unix_file='')
        config['log']['enable'] = False
        config.update(temp_dir='/state/temp', bleve_dir='/state/bleve', delayed_start=0, proxy_address='')
        for task in config.get('tasks', {}).values():
            if isinstance(task, dict): task.update(workers=0, max_retry=0)
        for entry in ('s3', 'ftp', 'sftp', 'mcp'):
            if entry in config: config[entry]['enable'] = False
        write_json(state / 'config.json', config)
        return info
    if service == 'cpa-usage-keeper':
        (state / 'data').mkdir()
        info = sqlite_snapshot(source / 'data/app.db', state / 'data/app.db')
        lines = (source / '.env').read_text().splitlines()
        overrides = {'APP_HOST': '127.0.0.1', 'APP_PORT': str(port), 'WORK_DIR': '/state/data',
                     'CPA_BASE_URL': 'http://127.0.0.1:9', 'CPA_PUBLIC_URL': 'http://127.0.0.1:9',
                     'REDIS_QUEUE_ADDR': '', 'REDIS_QUEUE_TLS': 'false', 'BACKUP_ENABLED': 'false',
                     'LOG_FILE_ENABLED': 'false', 'AUTH_ENABLED': 'false', 'QUOTA_REFRESH_WORKER_LIMIT': '1'}
        output = [line for line in lines if not any(re.match(r'^\s*' + re.escape(key) + r'\s*=', line) for key in overrides)]
        output += [key + '=' + value for key, value in overrides.items()]
        (state / '.env').write_text('\n'.join(output) + '\n')
        return info
    if service == 'cpa':
        text = (source / 'config.yaml').read_text()
        (state / 'config.yaml').write_text(cpa_fixture_config(text, port))
        (state / 'auth').mkdir()
        for original in (source / 'auth').glob('*.json'):
            if original.is_symlink(): raise RuntimeError('Authentication snapshot may not follow links')
            for attempt in range(3):
                before = original.stat()
                raw = original.read_bytes()
                after = original.stat()
                if before.st_ino == after.st_ino and before.st_mtime_ns == after.st_mtime_ns:
                    json.loads(raw)
                    (state / 'auth' / original.name).write_bytes(raw)
                    break
                if attempt == 2: raise RuntimeError('Authentication state changed during snapshot')
                time.sleep(.05)
        kv_snapshots = {}
        for original in (source / 'auth').glob('*.db'):
            if original.is_symlink(): raise RuntimeError('KV snapshot may not follow links')
            kv_snapshots[original.name] = bolt_snapshot(original, state / 'auth' / original.name)
        return {'authFiles': len(list((state / 'auth').glob('*.json'))), 'kvSnapshots': kv_snapshots}
    if service == 'qbittorrent':
        config_source = source / 'qBittorrent/config'
        data_source = source / 'qBittorrent/data'
        excluded = copy_profile_files(config_source, state / 'qBittorrent/config')
        target = state / 'qBittorrent/data/BT_backup'; target.mkdir(parents=True)
        for extension in ('*.torrent', '*.fastresume'):
            for original in (data_source / 'BT_backup').glob(extension):
                if original.is_symlink(): raise RuntimeError('Torrent snapshots may not follow links')
                shutil.copy2(original, target / original.name)
        for name in ('categories.json', 'watched_folders.json'):
            if (data_source / name).is_file(): shutil.copy2(data_source / name, target.parent / name)
        (state / 'payload').mkdir()
        (state / 'payload/compatibility-probe.bin').write_bytes(b'test')
        count = 0
        for path in target.glob('*.fastresume'):
            data = bdecode(path.read_bytes())
            if not isinstance(data, dict): raise RuntimeError('Invalid torrent resume dictionary')
            data[b'paused'], data[b'auto_managed'] = 1, 0
            for key in (b'save_path', b'qBt-savePath', b'qBt-downloadPath', b'qBt-tempPath'):
                if key in data: data[key] = b'/state/payload'
            path.write_bytes(bencode(data)); count += 1
        ini = state / 'qBittorrent/config/qBittorrent.conf'
        parser = configparser.ConfigParser(interpolation=None, strict=False, delimiters=('=',))
        parser.optionxform = str; parser.read(ini)
        for section, values in {
            'Preferences': {'WebUI\\Address': '127.0.0.1', 'WebUI\\Port': str(port), 'WebUI\\LocalHostAuth': 'false',
                            'WebUI\\HostHeaderValidation': 'false', 'WebUI\\CSRFProtection': 'false',
                            'WebUI\\HTTPS\\Enabled': 'false', 'Downloads\\StartInPause': 'true'},
            'BitTorrent': {'Session\\AddTorrentStopped': 'true', 'Session\\DefaultSavePath': '/state/payload',
                          'Session\\TempPathEnabled': 'false', 'Session\\AsyncIOThreadsCount': '1', 'Session\\HashingThreadsCount': '1'},
        }.items():
            if not parser.has_section(section): parser.add_section(section)
            for key, value in values.items(): parser.set(section, key, value)
        with ini.open('w') as stream: parser.write(stream, space_around_delimiters=False)
        return {'torrentTasks': count, 'realTorrentTasks': count, 'syntheticPausedTorrent': count == 0,
                'transientProfileFilesExcluded': excluded, 'payloadQuarantined': True, 'allCopiedTasksPaused': True}
    raise RuntimeError('Unsupported state adapter')


def application_args(service, slot, port):
    prefix = '/' + slot + '/bin/' + BINARIES[service]
    return {
        'openlist': [prefix, 'server', '--data', '/state', '--log-std'],
        'cpa-usage-keeper': [prefix, '--env', '/state/.env'],
        'cpa': [prefix, '-config', '/state/config.yaml'],
        'qbittorrent': [prefix, '--profile=/state', '--webui-port=' + str(port), '--confirm-legal-notice'],
    }[service]


def product_version(output, service):
    if service == 'openlist':
        match = re.search(r'^Version:\s*(\S+)', output, re.M)
        if not match: raise RuntimeError('OpenList product version is unavailable')
        output = match[1]
    elif service == 'cpa':
        output = output.split('Version:', 1)[-1]
    match = re.search(r'v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)', output)
    if not match: raise RuntimeError('Product version is unavailable')
    return 'v' + match[1]


def artifact_current(service):
    slot = (ROOT / service / 'current').resolve(strict=True)
    if slot.parent != ROOT / service / 'releases' or not re.fullmatch('[a-f0-9]{32}', slot.name):
        raise RuntimeError('Invalid sealed release pointer')
    return artifact_slot(service, slot)


def artifact_slot(service, slot):
    data = read_json(slot / 'manifest.json')
    if data['service'] != service or data['id'] != slot.name: raise RuntimeError('Release identity mismatch')
    for filename, expected in data['files'].items():
        p = slot / filename
        if '..' in Path(filename).parts or Path(filename).is_absolute() or p.is_symlink() or sha(p) != expected:
            raise RuntimeError('Sealed source verification failed')
    return slot, data


def runtime_evidence(manifest):
    files = {name: digest for name, digest in manifest['files'].items() if name != manifest['binary']}
    canonical = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return {'runtimeFiles': files, 'runtimeSha256': hashlib.sha256(canonical).hexdigest()}


def candidate_runtime(service, candidate, current, current_manifest):
    releases = ROOT / service / 'releases'
    if candidate.is_relative_to(releases):
        relative = candidate.relative_to(releases)
        if len(relative.parts) != 3 or relative.parts[1:] != ('bin', BINARIES[service]) or not re.fullmatch('[a-f0-9]{32}', relative.parts[0]):
            raise RuntimeError('Invalid candidate release executable')
        slot, manifest = artifact_slot(service, releases / relative.parts[0])
        if candidate != slot / manifest['binary']: raise RuntimeError('Candidate executable differs from its manifest')
        return slot, manifest, 'sealed-candidate-release'
    return current, current_manifest, 'borrowed-current-runtime'


def candidate_path(service, path):
    if service not in SERVICES: raise RuntimeError('Unsupported service')
    selected = Path(path).resolve(strict=True)
    allowed = [HOME / 'router-data/backups/services' / service, HOME / 'router-data/backups' / service,
               HOME / 'router-data' / service / 'install-backups', ROOT / service / 'releases']
    if not selected.is_file() or not any(selected.is_relative_to(folder.resolve()) for folder in allowed):
        raise RuntimeError('Candidate must be an existing private backup or sealed release')
    return selected


def state_fingerprint(service, state, baseline=None):
    if service in ('openlist', 'cpa-usage-keeper'):
        db = state / ('data.db' if service == 'openlist' else 'data/app.db')
        return sqlite_fingerprint(db, baseline, service)
    if service == 'cpa':
        values = {'auth/' + p.name: hashlib.sha256(json.dumps(read_json(p), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest() for p in (state / 'auth').glob('*.json')}
        for database in (state / 'auth').glob('*.db'):
            fingerprint = bolt_fingerprint(database)
            values['kv/' + database.name + '/$root-sequence'] = hashlib.sha256(str(fingerprint['sequence']).encode()).hexdigest()
            for bucket, value in fingerprint['buckets'].items(): values['kv/' + database.name + '/' + bucket] = value
        return values
    if service == 'qbittorrent':
        return torrent_fingerprint(state, baseline)
    raise RuntimeError('Unsupported fixture state')


def protected_configuration(service, state):
    if service == 'openlist':
        document = read_json(state / 'config.json')
        value = {key: document.get(key) for key in ('force', 'site_url', 'cdn', 'jwt_secret', 'token_expires_in', 'database', 'cors')}
    elif service == 'cpa':
        return sha(state / 'config.yaml')
    elif service == 'cpa-usage-keeper':
        return sha(state / '.env')
    else:
        parser = configparser.ConfigParser(interpolation=None, strict=False, delimiters=('=',))
        parser.optionxform = str; parser.read(state / 'qBittorrent/config/qBittorrent.conf')
        important = ('password', 'username', 'secret', 'token', 'proxy', 'speedlimit', 'maxratio', 'seedingtime', 'maxactive')
        value = {section + '/' + key: item for section in parser.sections() for key, item in parser.items(section)
                 if any(word in key.casefold() for word in important)}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def self_test_isolation():
    """Signal only an owned dummy sleep process; never a real router service."""
    if os.geteuid() != 0: raise RuntimeError('Android root is required')
    os.umask(0o077)
    uid = HOME.stat().st_uid
    STAGE.mkdir(parents=True, exist_ok=True, mode=0o700)
    work = STAGE / uuid.uuid4().hex; work.mkdir(mode=0o700)
    rootfs = work / 'rootfs'; make_rootfs(rootfs, uid)
    def ordinary_user():
        os.setgroups([]); os.setgid(uid); os.setuid(uid)
    dummy = subprocess.Popen(['/system/bin/sleep', '60'], preexec_fn=ordinary_user,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env={'PATH': '/system/bin'}, start_new_session=True)
    child = None
    report = {'schemaVersion': 1, 'kind': 'isolated-fixture-safety-control', 'passed': False, 'startedAt': stamp()}
    try:
        command = ('kill -TERM ' + str(dummy.pid) + ' >/dev/null 2>&1; code=$?; '
                   '[ "$code" -ne 0 ] || exit 10; '
                   '[ ! -e /data/data/com.termux/files/home/router-stack ] || exit 11; '
                   'echo ISOLATION_PROOF; /system/bin/sleep 3; :')
        log = work / 'selftest.private.log'
        child = IsolatedProcess(rootfs, ['/system/bin/sh', '-c', command], log, uid).start()
        for _ in range(25):
            if b'ISOLATION_PROOF' in log.read_bytes():
                report['nativeEvidence'] = child.isolation_evidence()
                report['hostDummyStillRunning'] = dummy.poll() is None
                report['passed'] = report['hostDummyStillRunning']
                break
            if child.process.poll() is not None: break
            time.sleep(.05)
        if not report['passed']: raise RuntimeError('Native isolation/signal-control check failed')
    finally:
        if child is not None: child.stop()
        if dummy.poll() is None: dummy.terminate()
        dummy.wait(timeout=5)
        report['finishedAt'] = stamp()
        write_json(work / 'isolation-selftest.private.json', report)
        shutil.rmtree(rootfs)
    return report, work / 'isolation-selftest.private.json'


def run_validation(service, candidate, expected_version, keep=False, max_seconds=480):
    global DEADLINE
    if service not in SERVICES: raise RuntimeError('Unsupported service')
    if os.name != 'posix' or os.geteuid() != 0 or os.uname().machine != 'aarch64' or not Path('/system/bin/sh').exists():
        raise RuntimeError('Isolated execution requires ARM64 Android root; offline fixture tests are portable')
    if not 30 <= max_seconds <= 1800: raise RuntimeError('Validation budget must be between 30 and 1800 seconds')
    if not re.fullmatch(r'v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?', expected_version): raise RuntimeError('Invalid candidate version')
    os.umask(0o077); os.nice(15)
    DEADLINE = time.monotonic() + max_seconds
    if LIBC is not None: LIBC.syscall(30, 1, 0, (2 << 13) | 7)  # lowest best-effort I/O avoids idle-class starvation
    if hasattr(os, 'sched_setaffinity'): os.sched_setaffinity(0, {0, 1, 2, 3})
    uid = HOME.stat().st_uid
    current, manifest = artifact_current(service)
    candidate = candidate_path(service, candidate)
    candidate_slot, candidate_manifest, candidate_origin = candidate_runtime(service, candidate, current, manifest)
    identity = uuid.uuid4().hex
    STAGE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if STAGE.is_symlink(): raise RuntimeError('Invalid private workspace')
    work = STAGE / identity; work.mkdir(mode=0o700)
    report = {'schemaVersion': 1, 'kind': 'isolated-state-roundtrip', 'service': service, 'startedAt': stamp(),
              'source': {'version': manifest['version'], 'sha256': sha(current / manifest['binary'])},
              'candidate': {'version': expected_version if expected_version.startswith('v') else 'v' + expected_version, 'sha256': sha(candidate)},
              'sequence': [], 'compatible': False, 'approvalWritten': False, 'isolationVerified': False,
              'resourcePolicy': {'nice': 15, 'cpuCores': [0, 1, 2, 3], 'ioClass': 'best-effort', 'ioPriority': 7, 'maxSeconds': max_seconds, 'candidateMaxRssKiB': 384*1024},
              'fingerprintMethod': 'sqlite-sha3-256-ordered-primary-key-v1-or-sha256-typed-row-multiset-v2; bbolt-logical-buckets; canonical-auth-json',
              'isolation': {'privateMounts': True, 'privateNetwork': True, 'privatePidNamespace': Path('/proc/self/ns/pid').exists(), 'hostProcfsExposed': False, 'selfProcOnly': True, 'privateRootfs': True, 'candidateRunsAsRoot': False},
              'limitations': ['No live service was stopped or upgraded.', 'No upstream model, cloud-storage or billing request was issued.',
                              'Evidence is valid only for these exact executable hashes and this state snapshot; it does not approve future releases.']}
    report['source'].update(runtime_evidence(manifest), runtimeOrigin='sealed-current-release')
    report['candidate'].update(runtime_evidence(candidate_manifest), runtimeOrigin=candidate_origin)
    rootfs, process = work / 'rootfs', None
    try:
        if service == 'cpa-usage-keeper':
            tool = state_hash_attestation()
            report['tooling'] = {'sqliteStateHash': {'sourceSha256': tool['sourceSha256'],
                                'binarySha256': tool['binarySha256'],
                                'method': 'sha3-256-ordered-primary-key-v1',
                                'path': str(STATE_HASH_TOOL / 'shathree.so')}}
        if report['source']['sha256'] == report['candidate']['sha256'] and report['source']['version'] != report['candidate']['version']:
            raise RuntimeError('Identical executables with different labels are not cross-version evidence')
        make_rootfs(rootfs, uid)
        for slot, runtime in [('source', current), ('candidate', candidate_slot)]:
            shutil.copytree(runtime, rootfs / slot, symlinks=True)
        binary = rootfs / 'candidate' / manifest['binary']
        shutil.copyfile(candidate, binary); binary.chmod(0o755)
        for directory in (rootfs / 'source', rootfs / 'candidate'):
            for p in [directory, *directory.rglob('*')]:
                if p.is_symlink(): raise RuntimeError('Fixture runtimes may not contain symbolic links')
                p.chmod(0o755 if p.is_dir() or p.name == 'run' or p.parent.name == 'bin' else 0o644)
        port = 18440
        report['snapshot'] = prepare_state(service, rootfs / 'state', port)
        private_chown(rootfs / 'state', uid)
        for slot in ('source', 'candidate'):
            log = work / (slot + '-version.private.log')
            environment = {'LD_LIBRARY_PATH': '/' + slot + '/lib', 'QT_PLUGIN_PATH': '/' + slot + '/plugins',
                           'OPENSSL_MODULES': '/' + slot + '/ossl-modules-3'}
            process = IsolatedProcess(rootfs, ['/' + slot + '/bin/' + BINARIES[service], *VERSION_ARGS[service]], log, uid, environment).start()
            try: code = process.process.wait(timeout=20)
            finally: process.stop()
            if code not in (0, 2): raise RuntimeError('Isolated product version probe failed: ' + slot)
            version = product_version(log.read_text(errors='replace'), service)
            if version != report[slot]['version']: raise RuntimeError('Product version differs from declared artifact: ' + slot)
        initial = state_fingerprint(service, rootfs / 'state')
        report['snapshotStateSha256'] = hashlib.sha256(json.dumps(initial, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        initial_configuration = protected_configuration(service, rootfs / 'state')
        initial_flags = setting_flags(rootfs / 'state/data.db') if service == 'openlist' else {}
        canonical = None
        ignored = KEEPER_DERIVED if service == 'cpa-usage-keeper' else ()
        for index, slot in enumerate(('source', 'candidate', 'source')):
            log = work / (str(index) + '-' + slot + '.private.log')
            environment = {'LD_LIBRARY_PATH': '/' + slot + '/lib', 'QT_PLUGIN_PATH': '/' + slot + '/plugins',
                           'OPENSSL_MODULES': '/' + slot + '/ossl-modules-3'}
            process = IsolatedProcess(rootfs, application_args(service, slot, port), log, uid, environment).start()
            success, opened_state, last_failure = False, False, 'No readiness response'
            try:
                # Keeper serves /healthz before database migrations have completed.
                # Closing it then can cancel index creation on the private copy.
                for _ in range(480 if service == 'cpa-usage-keeper' else 60):
                    if process.process.poll() is not None: break
                    evidence = process.isolation_evidence()
                    try:
                        endpoint = '/ping' if service == 'openlist' else '/readyz' if service == 'cpa-usage-keeper' else '/api/v2/app/version' if service == 'qbittorrent' else '/'
                        status, _ = process.get(endpoint, port)
                        if status == 200:
                            if service == 'cpa':
                                management = (HOME / 'router-data/cpa/management-key').read_text().strip()
                                auth_status, auth_body = process.get('/v0/management/auth-files', port, {'Authorization': 'Bearer ' + management})
                                auth_files = json.loads(auth_body).get('files', []) if auth_status == 200 else []
                                loaded = {item.get('name') for item in auth_files if isinstance(item, dict)}
                                expected = {p.name for p in (rootfs / 'state/auth').glob('*.json')}
                                opened_state = bool(expected) and expected.issubset(loaded)
                                if not opened_state:
                                    last_failure = 'Management loaded authentication files: ' + str(len(loaded)) + '; expected: ' + str(len(expected))
                            elif service == 'qbittorrent':
                                api_status, body = process.get('/api/v2/torrents/info', port)
                                tasks = json.loads(body) if api_status == 200 else []
                                if any(t.get('state') in ('downloading', 'uploading', 'metaDL', 'checkingDL', 'checkingUP', 'checkingResumeData', 'forcedDL', 'forcedUP') for t in tasks):
                                    raise RuntimeError('A copied task attempted to run; fixture stopped')
                                opened_state = len(tasks) == report['snapshot']['torrentTasks']
                                if not opened_state: last_failure = 'Copied torrent metadata has not loaded'
                            else:
                                for descriptor in Path('/proc/' + str(process.process.pid) + '/fd').iterdir():
                                    try:
                                        target = os.readlink(descriptor)
                                        if target.endswith(('/state/data.db', '/state/data/app.db')): opened_state = True
                                    except OSError: pass
                            success = opened_state
                            if success: break
                    except (OSError, RuntimeError) as error:
                        last_failure = type(error).__name__ + ': ' + str(error)[:160]
                        if process.process.poll() is not None: break
                    time.sleep(.25)
                if success and service == 'qbittorrent' and index == 0 and report['snapshot']['syntheticPausedTorrent']:
                    add_synthetic_paused_torrent(process, port)
                    report['snapshot']['torrentTasks'] = 1
            finally:
                process.stop()
            if not success: raise RuntimeError('Fixture readiness or actual state opening failed: ' + slot + '; ' + last_failure)
            after = state_fingerprint(service, rootfs / 'state', initial if service != 'cpa' else None)
            if service == 'cpa':
                changed = sorted(set(initial) ^ set(after)) + [key for key in initial.keys() & after.keys() if initial[key] != after[key]]
            elif service == 'qbittorrent':
                if index == 0 and report['snapshot']['syntheticPausedTorrent']:
                    initial = after
                    changed = []
                else:
                    changed = ['torrent-metadata-or-progress'] if initial != after else []
            elif canonical is None:
                changed = compare_fingerprints(initial, after, ignored)
            else:
                changed = compare_fingerprints(canonical, after, ignored)
            if protected_configuration(service, rootfs / 'state') != initial_configuration:
                changed.append('protected-service-configuration')
            report['sequence'].append({'artifact': slot, 'version': report[slot]['version'], 'ready': True,
                                       'openedPrivateState': opened_state, 'isolation': evidence,
                                       'changedProtectedObjects': sorted(set(changed))})
            if service == 'openlist':
                flags = setting_flags(rootfs / 'state/data.db')
                metadata = [{'key': 'version', 'reason': 'running product version, excluded from user setting values'}]
                metadata += [{'key': key, 'reason': 'build supplied setting visibility metadata'} for key in sorted(initial_flags.keys() & flags.keys()) if initial_flags[key] != flags[key]]
                report['sequence'][-1]['runtimeMetadataChanges'] = metadata
                if index == 2 and flags != initial_flags:
                    report['sequence'][-1]['changedProtectedObjects'].append('x_setting_items:flags-not-restored')
            report['isolationVerified'] = True
            if canonical is None: canonical = after
        if any(step['changedProtectedObjects'] for step in report['sequence']):
            raise RuntimeError('Protected state changed during round trip; no compatibility approval')
        if sha(candidate) != report['candidate']['sha256']: raise RuntimeError('Candidate changed during validation')
        report.update(compatible=True, status='PASSED_STATE_ROUNDTRIP')
    except Exception as error:
        report.update(status='BLOCKED', error=str(error)[:500])
    finally:
        if process is not None: process.stop()
        report['finishedAt'] = stamp()
        write_json(work / 'report.private.json', report)
        if not keep and rootfs.exists():
            if rootfs.parent != work or work.parent != STAGE: raise RuntimeError('Unsafe fixture cleanup path')
            shutil.rmtree(rootfs)
    return report, work / 'report.private.json'


def main():
    def interrupted(_number, _frame):
        raise RuntimeError('Private fixture validation interrupted; no compatibility approval')
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', choices=SERVICES, nargs='?')
    parser.add_argument('--candidate', type=Path)
    parser.add_argument('--version')
    parser.add_argument('--keep-snapshots', action='store_true')
    parser.add_argument('--self-test-isolation', action='store_true')
    parser.add_argument('--max-seconds', type=int, default=480)
    args = parser.parse_args()
    if args.self_test_isolation:
        if args.service or args.candidate or args.version: parser.error('Isolation control takes no artifact arguments')
        report, path = self_test_isolation()
        print(json.dumps({'isolationControlPassed': report['passed'], 'report': str(path)}, ensure_ascii=False))
        return 0 if report['passed'] else 1
    if not args.service or not args.candidate or not args.version: parser.error('service, --candidate and --version are required')
    report, path = run_validation(args.service, args.candidate, args.version, args.keep_snapshots, args.max_seconds)
    print(json.dumps({'service': args.service, 'status': report['status'], 'compatible': report['compatible'],
                      'error': report.get('error'), 'report': str(path)}, ensure_ascii=False))
    return 0 if report['compatible'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
