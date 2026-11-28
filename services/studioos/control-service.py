"""Forward runit termination to the verified guest API process, never force kill."""
import json
import os
import signal
from pathlib import Path

record = Path.home() / 'router-apps/studioos/api-process.json'
try:
    identity = json.loads(record.read_text())
    pid = int(identity['pid'])
    assert pid > 1
    process = Path('/proc') / str(pid)
    assert process.stat().st_uid == os.getuid()
    actual = process.joinpath('stat').read_text().rsplit(') ', 1)[1].split()[19]
    assert actual == identity['start_ticks']
    command = process.joinpath('cmdline').read_bytes().split(b'\0')
    assert b'/srv/studioos/serve.py' in command
    os.kill(pid, signal.SIGTERM)
except (OSError, ValueError, KeyError, TypeError, AssertionError):
    # Nonzero delegates to runit's normal signal handling. Never signal a stale
    # PID, a different service, or the supervisor process group.
    raise SystemExit(1)
