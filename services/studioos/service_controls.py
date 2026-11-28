"""Install runit control hooks; also usable on an existing service directory."""
import os
import shlex
from pathlib import Path


def install_controls(service):
    prefix = Path(os.environ['PREFIX'])
    home = Path.home()
    controls = service / 'control'
    controls.mkdir(mode=0o700, exist_ok=True)
    script = ('#!' + str(prefix / 'bin/sh') + '\nexec '
              + shlex.quote(str(prefix / 'bin/python')) + ' '
              + shlex.quote(str(home / 'router-apps/studioos/control-service.py')) + '\n')
    for name in ('t', 'i'):
        path = controls / name
        path.write_text(script)
        path.chmod(0o700)


if __name__ == '__main__':
    install_controls(Path.home() / 'router-stack/services/studioos')
