"""Fixed additional binary services and their non-ELF runtime resources.

Importing this module performs no service action and reads no credentials.
Runtime/native recovery allowlists must be kept in step with this fixed list.
"""
from pathlib import Path
import os
import shutil


EXTRA_SPECS = {
    'aria2': {'binary': 'aria2c', 'args': ['--version'], 'package': 'aria2',
              'port': 6800, 'kind': 'binary', 'readiness': 'aria2-rpc',
              'busyGuard': 'aria2', 'stateCompatibilityRequired': True},
    'caddy': {'binary': 'caddy', 'args': ['version'], 'package': 'caddy',
              'port': 6880, 'kind': 'binary', 'readiness': 'http',
              'versionFallback': 'package'},
    'adguardhome': {'binary': 'AdGuardHome', 'args': ['--version'],
                   'repo': 'AdguardTeam/AdGuardHome', 'port': 3001,
                   'kind': 'binary', 'readiness': 'adguard-http-dns',
                   'stateCompatibilityRequired': True},
    'router-admin': {'binary': 'router-admin', 'args': [], 'port': 9090,
                     'kind': 'binary', 'readiness': 'admin-http',
                     'versionFallback': 'content', 'skipVersionCommand': True,
                     'stateCompatibilityRequired': True},
    'samba': {'binary': 'smbd', 'args': ['--version'], 'package': 'samba',
              'port': 445, 'kind': 'binary', 'readiness': 'smb-tcp',
              'rootRuntime': True, 'pidFile': '/data/adb/router-samba/supervised.pid',
              'stateCompatibilityRequired': True,
              'resources': ['lib/samba', 'libexec/samba'],
              'optionalResources': ['lib/python3.14'],
              'migrationTarget': '/data/adb/router-samba/samba-root.sh',
              'helpers': ['nmbd', 'smbstatus', 'smbpasswd', 'smbclient', 'testparm']},
}


def _source_file(path, prefix):
    """Resolve packaged absolute PREFIX symlinks within the extracted prefix."""
    path, prefix = Path(path), Path(prefix)
    canonical_prefix = Path('/data/data/com.termux/files/usr')
    for _ in range(40):
        if not path.is_symlink():
            break
        target = Path(os.readlink(path))
        if target.is_absolute():
            if not target.is_relative_to(canonical_prefix):
                raise RuntimeError('Resource link escapes the packaged runtime')
            path = prefix / target.relative_to(canonical_prefix)
        else:
            path = path.parent / target
    else:
        raise RuntimeError('Resource link cycle')
    if not path.resolve().is_relative_to(prefix.resolve()) or not path.is_file():
        raise RuntimeError('Resource is outside its packaged runtime')
    return path


def snapshot_resources(spec, prefix, destination, pending):
    """Copy fixed resources as regular files and append ELF members to pending.

    The caller must process pending through the normal private dependency closure.
    Samba additionally needs the fixed root runtime launcher; LD_LIBRARY_PATH
    alone cannot redirect its compiled absolute MODULESDIR/libexec paths.
    """
    prefix, destination = Path(prefix), Path(destination)
    copied = []
    resources = [*spec.get('resources', []), *[p for p in spec.get('optionalResources', []) if (prefix / p).exists()]]
    for relative in resources:
        source_dir = prefix / relative
        if not source_dir.is_dir() or source_dir.is_symlink():
            raise RuntimeError('Required service resource directory is missing')
        for source in sorted(source_dir.rglob('*')):
            if source.is_dir():
                if source.is_symlink():
                    raise RuntimeError('Resource directory links are not supported')
                continue
            resolved = _source_file(source, prefix)
            target = destination / source.relative_to(prefix)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(resolved, target)
            target.chmod(0o755 if relative.startswith('libexec/') else 0o644)
            with target.open('rb') as stream:
                if stream.read(4) == b'\x7fELF':
                    pending.append(target)
            copied.append(target.relative_to(destination).as_posix())
    for name in spec.get('helpers', []):
        source = prefix / 'bin' / name
        if not source.exists():
            continue
        target = destination / 'bin' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_source_file(source, prefix), target)
        target.chmod(0o755)
        with target.open('rb') as stream:
            if stream.read(4) == b'\x7fELF':
                pending.append(target)
        copied.append(target.relative_to(destination).as_posix())
    return copied


def binary_readiness(name):
    """Non-secret, fixed endpoint metadata for controller integration."""
    if name == 'aria2':
        return {'method': 'aria2.getVersion', 'url': 'http://127.0.0.1:6800/jsonrpc',
                'secretFile': 'router-data/aria2/aria2.conf', 'secretField': 'rpc-secret'}
    if name == 'caddy':
        return {'url': 'http://127.0.0.1:6880/', 'statuses': [200]}
    if name == 'adguardhome':
        return {'url': 'http://127.0.0.1:3001/control/status', 'statuses': [200, 401, 403],
                'dnsConfiguration': 'router-data/adguardhome/AdGuardHome.yaml'}
    if name == 'router-admin':
        return {'url': 'http://127.0.0.1:9090/api/health', 'statuses': [200]}
    if name == 'samba':
        return {'host': '127.0.0.1', 'port': 445,
                'pidFile': '/data/adb/router-samba/supervised.pid'}
    raise ValueError('Unsupported additional binary service')
