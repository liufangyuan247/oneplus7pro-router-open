"""Install the native updater alongside the existing Termux StudioOS service."""
import json
import os
import shlex
import subprocess
import time
from pathlib import Path

os.umask(0o077)
if Path('/data/local/router-releases/studioos-updater/current/manifest.json').is_file():
    raise SystemExit('Updater uses isolated releases; use router-release check-import/import studioos-updater')
app = Path.home() / "router-apps/studioos"
service = Path.home() / "router-stack/services/studioos-updater"
prefix = Path(os.environ["PREFIX"])
updates = app / "updates"
updates.mkdir(parents=True, exist_ok=True)
config = updates / "config.json"
if not config.exists():
    config.write_text(json.dumps({"enabled": True, "github_repository": "liufangyuan247/OPCStudioOS",
                                  "github_poll_seconds": 300}, indent=2))
if service.exists():
    raise SystemExit("Updater already installed; replace its script while stopped")
candidate = updates / ".updater-service"
(candidate / "log/main").mkdir(parents=True)
script = app / "auto-update.py"
if not script.is_file():
    raise SystemExit("Copy auto-update.py to the application directory first")
(candidate / "run").write_text("#!" + str(prefix / "bin/sh") + "\nexec 2>&1\nexec "
                             + shlex.quote(str(prefix / "bin/python")) + " -u " + shlex.quote(str(script)) + "\n")
(candidate / "log/run").write_text("#!" + str(prefix / "bin/sh") + "\nexec "
    + shlex.quote(str(prefix / "bin/svlogd")) + " -tt " + shlex.quote(str(service / "log/main")) + "\n")
(candidate / "run").chmod(0o700)
(candidate / "log/run").chmod(0o700)
(candidate / "log/main/config").write_text("s1048576\nn3\n")
candidate.rename(service)
deadline = time.monotonic() + 20
while not (service / "supervise/ok").exists():
    if time.monotonic() > deadline:
        raise SystemExit("runit has not discovered the updater; verify runsvdir is running")
    time.sleep(0.5)
subprocess.run(["sv", "up", str(service)], check=True, timeout=10)
print(json.dumps({"service": "studioos-updater", "config": str(config), "status": "installed"}))
