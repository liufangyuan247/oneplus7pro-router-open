"""Prefer Android's sdcardfs view of RouterShare without changing its contents."""
import argparse
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

BASE = Path('/data/adb/router-samba')
CONFIG = BASE / 'smb.conf'
NORMAL = Path('/storage/emulated/0/RouterShare')
FAST = Path('/mnt/pass_through/0/emulated/0/RouterShare')
TESTPARM = '/data/data/com.termux/files/usr/bin/testparm'


def same_directory(normal, fast):
    """A private marker must be visible through both views of this directory."""
    if not normal.is_dir() or not fast.is_dir():
        return False
    marker = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.samba-path-check-', dir=normal, delete=False) as stream:
            marker = Path(stream.name)
            expected = secrets.token_bytes(32)
            stream.write(expected)
            stream.flush()
        return (fast / marker.name).read_bytes() == expected
    except OSError:
        return False
    finally:
        if marker is not None:
            marker.unlink(missing_ok=True)


def shared_path_span(text):
    section = re.search(r'(?im)^\[Shared\][ \t]*\r?\n(?P<body>.*?)(?=^\[|\Z)', text, re.S)
    if section is None:
        raise ValueError('Missing Shared section; configuration unchanged')
    paths = list(re.finditer(r'(?im)^([ \t]*path[ \t]*=[ \t]*)([^\r\n]+)', section['body']))
    if len(paths) != 1:
        raise ValueError('Expected one Shared path; configuration unchanged')
    match = paths[0]
    return (section.start('body') + match.start(2), section.start('body') + match.end(2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if os.getuid() != 0:
        raise SystemExit('Run as root')
    os.umask(0o077)
    original = CONFIG.read_bytes()
    text = original.decode('utf-8')
    start, end = shared_path_span(text)
    current = text[start:end].strip()
    if current not in (str(NORMAL), str(FAST)):
        print('SAMBA_SHARE_PATH custom_path_preserved')
        return
    mounts = Path('/proc/mounts').read_text().splitlines()
    mounted = any(line.split()[1:3] == ['/mnt/pass_through/0/emulated', 'sdcardfs'] for line in mounts)
    selected = FAST if mounted and same_directory(NORMAL, FAST) else NORMAL
    changed = current != str(selected)
    print(f'SAMBA_SHARE_PATH path={selected} changed={str(changed).lower()} check={str(args.check).lower()}')
    if not changed or args.check:
        return
    candidate = (text[:start] + str(selected) + text[end:]).encode('utf-8')
    pending = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.share-path-', dir=BASE, delete=False) as stream:
            pending = Path(stream.name)
            stream.write(candidate)
            stream.flush()
            os.fsync(stream.fileno())
        result = subprocess.run([TESTPARM, '-s', str(pending)], capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError('testparm rejected configuration; original retained')
        if CONFIG.read_bytes() != original:
            raise RuntimeError('Concurrent configuration change; original retained')
        backup = BASE / ('smb.conf.before-share-path-' + str(time.time_ns()))
        with backup.open('xb') as stream:
            stream.write(original)
        pending.chmod(CONFIG.stat().st_mode & 0o777)
        os.replace(pending, CONFIG)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
