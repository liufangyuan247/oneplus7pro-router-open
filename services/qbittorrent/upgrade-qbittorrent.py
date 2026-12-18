#!/data/data/com.termux/files/usr/bin/python
"""Compatibility entrypoint: no shared packages or library writes are allowed."""
import argparse
import json
import os
from pathlib import Path
import subprocess

SERVICE = 'qbittorrent'
BROKER = '/data/local/router-releases/bin/router-release'
SU = '/data/data/com.termux/files/usr/bin/su'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--rollback', type=Path)
    args = parser.parse_args()
    action = 'rollback' if args.rollback else 'upgrade'
    command = [BROKER, action, SERVICE] if os.geteuid() == 0 else [SU, '-c', BROKER + ' ' + action + ' ' + SERVICE]
    result = subprocess.run(command, capture_output=True, text=True, timeout=25)
    if result.returncode:
        raise RuntimeError('独立发布任务提交失败：' + result.stdout[-500:])
    data = json.loads(result.stdout)
    return dict(data, ok=True, queued=True, message='已提交独立发布任务，请查看任务状态；旧软件包备份不再用于自动回退')


if __name__ == '__main__':
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False))
        raise SystemExit(1)
