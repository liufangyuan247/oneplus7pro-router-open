"""Single-worker API entry point. Configuration and data survive release swaps."""
import os
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

base = Path('/srv/studioos')
load_dotenv(base / 'config' / 'runtime.env', override=True)
release = (base / 'current').resolve(strict=True)
os.chdir(release)
sys.path.insert(0, str(release / 'apps' / 'api'))
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
os.environ.setdefault('PYTHONUNBUFFERED', '1')
os.environ.setdefault('TIKTOKEN_CACHE_DIR', str(base / 'cache' / 'tiktoken'))

if __name__ == '__main__':
    import uvicorn

    # PRoot does not reliably forward runit's SIGTERM to the guest Python.
    # Publish the actual process identity for the host's graceful control hook.
    process_file = base / 'api-process.json'
    pending = process_file.with_suffix('.json.new')
    identity = {'pid': os.getpid(),
                'start_ticks': Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19]}
    pending.write_text(json.dumps(identity))
    pending.chmod(0o600)
    pending.replace(process_file)
    try:
        uvicorn.run('studio_os.main:app', host=os.environ.get('STUDIOOS_LISTEN_HOST', '127.0.0.1'),
                    port=int(os.environ.get('STUDIOOS_LISTEN_PORT', '8000')),
                    workers=1, loop='asyncio', http='h11', access_log=False,
                    timeout_graceful_shutdown=120)
    finally:
        if process_file.exists() and json.loads(process_file.read_text()) == identity:
            process_file.unlink()
