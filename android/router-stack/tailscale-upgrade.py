#!/data/data/com.termux/files/usr/bin/python
"""Root-owned, durable Tailscale pair upgrades. No caller-controlled paths or URLs."""
import argparse
import datetime as dt
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import time
import urllib.request
import urllib.parse
import uuid

BASE = Path('/data/adb/tailscale')
PREFIX = Path('/data/data/com.termux/files/usr')
UPDATES = BASE / 'updates'
STATUS = UPDATES / 'status.json'
POLICY = UPDATES / 'policy.json'
CONTROL = BASE / 'bin/tailscale-control'
RECOVER = BASE / 'bin/tailscale-upgrade-recover'
OFFICIAL = 'https://pkgs.tailscale.com/stable/'
VERSION = re.compile(r'^\d+\.\d+\.\d+$')
TERMINAL = {'SUCCEEDED', 'UP_TO_DATE', 'ROLLED_BACK', 'RECOVERED', 'FAILED', 'DEFERRED', 'VALIDATED'}
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def safe_response(response):
    url = urllib.parse.urlsplit(response.geturl())
    if url.scheme != 'https' or url.hostname not in ('pkgs.tailscale.com', 'api.github.com'):
        raise RuntimeError('拒绝非官方 HTTPS 下载重定向')


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + '.new-' + uuid.uuid4().hex)
    with temp.open('w', encoding='utf-8') as f:
        os.chmod(temp, 0o600)
        f.write(json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {} if default is None else default


def state(**changes):
    data = read_json(STATUS)
    data.update(changes)
    data['updatedAt'] = now()
    if changes.get('phase') in TERMINAL:
        data['running'] = False
        data['finishedAt'] = now()
    atomic(STATUS, data)
    return data


def command(args, timeout=30):
    result = subprocess.run(list(map(str, args)), capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(Path(str(args[0])).name + ' 执行失败')
    return result.stdout.decode(errors='replace')


def version(binary, daemon=False):
    value = command([binary, '--version' if daemon else 'version']).splitlines()[0].strip()
    if not VERSION.fullmatch(value):
        raise RuntimeError('无法确认 Tailscale 程序版本')
    return value


def snapshot():
    args = [BASE / 'bin/tailscale', '--socket=' + str(BASE / 'run/tailscaled.sock')]
    return {'status': json.loads(command(args + ['status', '--json'])),
            'prefs': json.loads(command(args + ['debug', 'prefs']))}


def healthy(before, expected, timeout=90):
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = snapshot()
            status, old = current['status'], before['status']
            keys = ('AdvertiseRoutes', 'RouteAll', 'CorpDNS', 'WantRunning', 'ShieldsUp',
                    'ExitNodeID', 'ExitNodeIP', 'NoSNAT', 'NetfilterMode', 'OperatorUser', 'AdvertiseTags')
            prefs_ok = all(current['prefs'].get(k) == before['prefs'][k] for k in keys if k in before['prefs'])
            identity_ok = status.get('Self', {}).get('ID') == old.get('Self', {}).get('ID')
            ips_ok = sorted(status.get('TailscaleIPs') or []) == sorted(old.get('TailscaleIPs') or [])
            routes_ok = set(old.get('Self', {}).get('PrimaryRoutes') or []) <= set(status.get('Self', {}).get('PrimaryRoutes') or [])
            pid = (BASE / 'run/tailscaled.pid').read_text().strip()
            process_ok = pid.isdigit() and os.path.samefile('/proc/' + pid + '/exe', BASE / 'bin/tailscaled')
            versions_ok = (status.get('Version', '').split('-')[0] == expected and
                           version(BASE / 'bin/tailscale') == expected and version(BASE / 'bin/tailscaled', True) == expected)
            if (status.get('BackendState') == 'Running' and status.get('Self', {}).get('Online') and
                    prefs_ok and identity_ok and ips_ok and routes_ok and process_ok and versions_ok):
                return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError('在线状态、节点身份、版本或子网路由验证失败')
        time.sleep(2)


def get(url, limit=2 * 1024 * 1024):
    with HTTP.open(url, timeout=30) as response:
        safe_response(response)
        data = response.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError('更新元数据超出大小限制')
    return data


def latest():
    data = json.loads(get(OFFICIAL + '?mode=json'))
    target = data.get('Version', '')
    if not VERSION.fullmatch(target):
        raise RuntimeError('官方稳定版版本号无效')
    name = 'tailscale_' + target + '_arm64.tgz'
    if data.get('Tarballs', {}).get('arm64') != name:
        raise RuntimeError('官方 ARM64 文件名不匹配')
    return target, name


def newer(left, right):
    return tuple(map(int, left.split('.'))) > tuple(map(int, right.split('.')))


def payload(target, name, work):
    digest = get(OFFICIAL + name + '.sha256', 4096).decode().split()[0]
    if not re.fullmatch(r'[0-9a-fA-F]{64}', digest):
        raise RuntimeError('官方 SHA256 无效')
    archive = work / 'package.tgz'
    received = 0
    start = last_update = time.monotonic()
    sha = hashlib.sha256()
    with HTTP.open(OFFICIAL + name, timeout=30) as response, archive.open('wb') as out:
        safe_response(response)
        total = int(response.headers.get('Content-Length', '0'))
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            received += len(chunk)
            if received > 192 * 1024**2 or time.monotonic() - start > 480:
                raise RuntimeError('更新包下载超限或超时')
            sha.update(chunk)
            out.write(chunk)
            if time.monotonic() - last_update >= 1:
                state(downloadedBytes=received, totalBytes=total)
                last_update = time.monotonic()
    if sha.hexdigest().lower() != digest.lower():
        raise RuntimeError('更新包 SHA256 不匹配')
    result = work / 'payload'
    result.mkdir()
    with tarfile.open(archive) as tar:
        for name in ('tailscale', 'tailscaled'):
            member = tar.getmember('tailscale_' + target + '_arm64/' + name)
            if not member.isfile() or not 0 < member.size < 256 * 1024**2:
                raise RuntimeError('更新包包含无效程序')
            with tar.extractfile(member) as src, (result / name).open('wb') as dest:
                shutil.copyfileobj(src, dest)
            (result / name).chmod(0o700)
    return result


def preflight(directory, target):
    for name in ('tailscale', 'tailscaled'):
        binary = directory / name
        with binary.open('rb') as f:
            header = f.read(64)
        if len(header) < 64 or header[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', header, 18)[0] != 183:
            raise RuntimeError('候选程序不是 ARM64 ELF')
        if version(binary, name == 'tailscaled') != target:
            raise RuntimeError('候选程序版本不一致')


def control(action):
    command([CONTROL, 'upgrade-' + action + '-daemon'], timeout=45)


def install(source, destination):
    temp = destination.with_name(destination.name + '.upgrade-new')
    shutil.copy2(source, temp)
    temp.chmod(0o755)
    with temp.open('rb') as f:
        os.fsync(f.fileno())
    os.replace(temp, destination)


def backup_version():
    pointer = UPDATES / 'last-backup'
    if not pointer.exists():
        return None
    backup = Path(pointer.read_text().strip())
    if (backup.parent != BASE / 'backups' or not re.fullmatch(r'upgrade-[0-9a-f]{32}', backup.name)
            or backup.is_symlink() or not backup.is_dir()):
        raise RuntimeError('恢复点无效')
    return backup


def transaction(directory, target, before, task, restore_state=None, expected=None):
    old = version(BASE / 'bin/tailscale')
    backup = BASE / 'backups' / ('upgrade-' + task['id'])
    backup.mkdir(parents=True, mode=0o700)
    for name in ('tailscale', 'tailscaled'):
        shutil.copy2(BASE / 'bin' / name, backup / name)
    (backup / 'binaries.sha256').write_text(''.join(hashlib.sha256((backup / name).read_bytes()).hexdigest() + '  ' + name + '\n' for name in ('tailscale', 'tailscaled')))
    atomic(backup / 'version', old)
    atomic(backup / 'before.json', before)
    atomic(backup / 'createdAt', now())
    if (BASE / 'enabled').exists():
        (backup / 'was-enabled').touch(mode=0o600)
    pending = UPDATES / 'pending'
    prepared = UPDATES / ('.pending-' + task['id'])
    prepared.mkdir(mode=0o700)
    for name, value in {'id': task['id'], 'backup': str(backup), 'phase': 'prepared', 'target': target}.items():
        atomic(prepared / name, value)
    os.rename(prepared, pending)
    command(['/system/bin/sync'])
    try:
        state(phase='BACKING_UP', message='暂停服务并保存一致的登录状态备份')
        control('stop')
        shutil.copytree(BASE / 'state', backup / 'state', symlinks=True)
        command(['/system/bin/sync'])
        atomic(pending / 'phase', 'switching')
        state(phase='INSTALLING', message='正在成对替换 Tailscale 程序')
        for name in ('tailscale', 'tailscaled'):
            install(directory / name, BASE / 'bin' / name)
        if restore_state:
            new_state = UPDATES / ('rollback-state-' + task['id'])
            shutil.copytree(restore_state, new_state, symlinks=True)
            os.rename(BASE / 'state', UPDATES / ('pre-rollback-state-' + task['id']))
            os.rename(new_state, BASE / 'state')
        state(phase='RECONNECTING', message='正在重新连接，网页暂时断开不影响后台任务')
        control('start')
        state(phase='VERIFYING', message='正在验证版本、节点身份、在线状态和子网路由')
        healthy(expected or before, target)
    except BaseException as error:
        command(['/system/bin/sh', RECOVER, 'owned'], timeout=90)
        control('start')
        healthy(before, old)
        state(phase='ROLLED_BACK', ok=False, rolledBack=True, version=old,
              error=str(error)[:400] or '任务被中断',
              message='升级未完成，已恢复并验证升级前的程序、登录状态与路由')
        raise
    atomic(UPDATES / 'last-backup', str(backup))
    atomic(pending / 'phase', 'committed')
    state(phase='SUCCEEDED', ok=True, version=target, hasBackup=True, backupVersion=old,
          message='Tailscale 已完成升级并通过连接与路由验证')
    shutil.rmtree(pending)
    (UPDATES / 'failed-version').unlink(missing_ok=True)
    try:
        backups = sorted((BASE / 'backups').glob('upgrade-*'), key=lambda p:p.stat().st_mtime, reverse=True)
        for extra in backups[2:]:
            if re.fullmatch(r'upgrade-[0-9a-f]{32}', extra.name) and not extra.is_symlink():
                shutil.rmtree(extra)
    except OSError:
        pass  # Retention housekeeping must never undo a verified installation.


def policy():
    return read_json(POLICY, {'enabled': False, 'hour': 4})


def maintenance_window():
    settings = policy()
    hour = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).hour
    return settings['enabled'] and hour == settings['hour']


def busy():
    text = command([PREFIX / 'bin/ss', '-Htn'])
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        peer = fields[4].rsplit(':', 1)[0].strip('[]').removeprefix('::ffff:')
        try:
            address = ipaddress.ip_address(peer)
            tail = address in ipaddress.ip_network('100.64.0.0/10') if address.version == 4 else address in ipaddress.ip_network('fd7a:115c:a1e0::/48')
        except ValueError:
            continue
        if tail and (int(fields[1]) or int(fields[2]) or fields[3].endswith((':8022', ':9090'))):
            return True
    paths = [Path('/sys/class/net/tailscale0/statistics') / x for x in ('rx_bytes', 'tx_bytes')]
    try:
        before = sum(int(p.read_text()) for p in paths)
        time.sleep(2)
        return sum(int(p.read_text()) for p in paths) - before > 128 * 1024
    except OSError:
        return True


def run(task):
    work = UPDATES / task['id']
    work.mkdir(mode=0o700)
    target = None
    try:
        before = snapshot()
        if before['status'].get('BackendState') != 'Running' or not before['status'].get('Self', {}).get('Online'):
            raise RuntimeError('当前 Tailscale 未正常在线，请先恢复现有连接')
        old = version(BASE / 'bin/tailscale')
        state(fromVersion=old)
        restore_state = None
        expected = None
        if task['kind'] == 'rollback':
            backup = backup_version()
            if backup is None:
                raise RuntimeError('尚无可用恢复点')
            target = (backup / 'version').read_text().strip()
            command(['/system/bin/sh', '-c', 'cd "$1" && /system/bin/sha256sum -c binaries.sha256', 'sh', backup])
            directory, restore_state = backup, backup / 'state'
            expected = read_json(backup / 'before.json')
        else:
            state(phase='CHECKING', message='正在检查官方稳定版')
            target, name = latest()
            if not newer(target, old) and task['kind'] != 'verify':
                state(phase='UP_TO_DATE', ok=True, version=old, message='当前已是稳定版，无需重启')
                return
            if task.get('automatic'):
                failed = UPDATES / 'failed-version'
                if failed.exists() and failed.read_text().strip() == target:
                    state(phase='DEFERRED', message='此版本此前失败，已暂停自动重试')
                    return
                request = urllib.request.Request('https://api.github.com/repos/tailscale/tailscale/releases/tags/v' + target, headers={'User-Agent':'Router-Tailscale-Updater'})
                release = json.loads(get(request))
                published = dt.datetime.fromisoformat(release['published_at'].replace('Z', '+00:00'))
                if dt.datetime.now(dt.timezone.utc) - published < dt.timedelta(hours=24) or busy():
                    state(phase='DEFERRED', message='版本观察期未满或有远程活动，顺延到后续维护窗口')
                    return
            state(phase='DOWNLOADING', targetVersion=target, message='正在下载官方 ARM64 更新包')
            if shutil.disk_usage(BASE).free < 512 * 1024**2:
                raise RuntimeError('可用空间不足 512 MiB')
            directory = payload(target, name, work)
        if not VERSION.fullmatch(target):
            raise RuntimeError('目标版本无效')
        state(phase='PREFLIGHT', targetVersion=target, message='正在校验架构及两个程序的版本')
        preflight(directory, target)
        if task['kind'] == 'verify':
            state(phase='VALIDATED', ok=True, version=old, message='官方候选包校验通过，未重启现有服务')
            return
        if task.get('automatic') and (not maintenance_window() or busy()):
            state(phase='DEFERRED', message='维护设置已改变、窗口已结束或出现远程活动，已取消本次自动安装')
            return
        healthy(before, old, timeout=0)
        transaction(directory, target, before, task, restore_state, expected)
    except BaseException as error:
        if target and VERSION.fullmatch(target):
            atomic(UPDATES / 'failed-version', target)
        if read_json(STATUS).get('phase') not in ('ROLLED_BACK', 'RECOVERED'):
            state(phase='FAILED', ok=False, error=str(error)[:400] or '任务被中断', message='任务失败，请查看升级状态')
    finally:
        if not (UPDATES / 'pending').exists():
            shutil.rmtree(work, ignore_errors=True)


def lock_worker():
    f = (UPDATES / 'worker.lock').open('a')
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def status():
    data = read_json(STATUS, {'phase':'IDLE', 'running':False})
    lock = lock_worker()
    if lock:
        try:
            if (UPDATES / 'pending').exists():
                command(['/system/bin/sh', RECOVER, 'owned'], timeout=90)
                data = read_json(STATUS)
            elif data.get('running'):
                data = state(phase='FAILED', ok=False, error='后台任务意外退出，尚未进入安装或已完成恢复')
            if data.get('phase') == 'RECOVERED':
                recovery = UPDATES / 'recovery-backup'
                backup = Path(recovery.read_text().strip()) if recovery.exists() else backup_version()
                if backup:
                    try:
                        healthy(read_json(backup / 'before.json'), data['version'], timeout=0)
                        data = state(phase='ROLLED_BACK', message='中断后已恢复并验证原版本')
                    except Exception:
                        pass
        finally:
            lock.close()
    backup = backup_version()
    data['policy'] = policy()
    data['hasBackup'] = backup is not None
    if backup:
        data['backupVersion'] = (backup / 'version').read_text().strip()
    return data


def start(kind, automatic=False):
    if automatic and not maintenance_window():
        return status()
    with (UPDATES / 'control.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        lock = lock_worker()
        if lock is None:
            return status()
        if (UPDATES / 'pending').exists():
            command(['/system/bin/sh', RECOVER, 'owned'], timeout=90)
        task = {'id':uuid.uuid4().hex, 'kind':kind, 'phase':'QUEUED', 'running':True,
                'automatic':automatic, 'startedAt':now(), 'message':'升级任务已交给独立后台进程'}
        atomic(STATUS, task)
        with (UPDATES / 'worker.log').open('ab') as log:
            subprocess.Popen([str(PREFIX / 'bin/python'), str(BASE / 'bin/tailscale-upgrade.py'),
                              'worker', '--fd', str(lock.fileno())], pass_fds=(lock.fileno(),),
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        lock.close()
        return status()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start','rollback','verify','status','settings','auto','worker'])
    parser.add_argument('--fd', type=int)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError('升级管理器必须由 Root 运行')
    os.umask(0o077)
    UPDATES.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ.update(HOME=str(BASE), XDG_CACHE_HOME=str(BASE / 'cache'), TMPDIR=str(BASE / 'tmp'),
                      LD_LIBRARY_PATH=str(PREFIX / 'lib'), PATH=str(PREFIX / 'bin') + ':/system/bin')
    if args.action == 'worker':
        if args.fd is None:
            raise RuntimeError('Missing inherited lock')
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt('任务超时或被中断')))
        signal.alarm(1200)
        task = read_json(STATUS)
        state(pid=os.getpid())
        try:
            run(task)
        finally:
            os.close(args.fd)
        return
    if args.action == 'settings':
        data = json.loads(sys.stdin.buffer.read(4097))
        if set(data) != {'enabled','hour'} or type(data['enabled']) is not bool or type(data['hour']) is not int or not 0 <= data['hour'] <= 23:
            raise RuntimeError('自动安装设置无效')
        atomic(POLICY, data)
        result = status()
    elif args.action == 'status':
        result = status()
    else:
        result = start('upgrade' if args.action in ('start','auto') else args.action, args.action == 'auto')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'error':str(error)[:400]}, ensure_ascii=False))
        sys.exit(1)
