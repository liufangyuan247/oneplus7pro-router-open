"""Snapshot application assets for private Node/Python runtimes.

This module never changes a service, installs a package, or copies live user
configuration. The controller supplies an empty release directory and separately
copies the interpreter and every ELF dependency reported by ``nativeFiles``.
Returned launch paths use $HERE so they remain valid after the draft is sealed.
"""
import json
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat


APP_NAMES = ('pairdrop', 'searxng', 'browser-mcp', 'studioos-updater')
PYTHON_VERSION = '3.14'
APP_SPECS = {
    'pairdrop': {'binary': 'node', 'args': ['--version'], 'port': 3000,
                 'runtimePackage': 'nodejs-lts', 'appRuntime': True},
    'searxng': {'binary': 'python3.14', 'args': ['--version'], 'port': 8888,
                'runtimePackage': 'python', 'appRuntime': True},
    'browser-mcp': {'binary': 'node', 'args': ['--version'], 'port': 0,
                    'runtimePackage': 'nodejs-lts', 'appRuntime': True},
    'studioos-updater': {'binary': 'python3.14', 'args': ['--version'], 'port': 0,
                        'runtimePackage': 'python', 'appRuntime': True},
}


def migration_replacements(name, entrypoint):
    """Exact known launchers only; migration rejects changed layouts upstream."""
    if name not in APP_NAMES or str(entrypoint) != '/data/local/router-releases/' + name + '/current/run':
        raise RuntimeError('Invalid private application entrypoint')
    if name == 'pairdrop':
        old = 'exec "$PREFIX/bin/node" server/index.js'
        directory = 'cd "$APP/current"'
    elif name == 'searxng':
        old = 'exec nice -n 10 "$APP/venv/bin/python" "$HOME/router-apps/searxng/serve.py"'
        directory = 'cd "$APP" || exit 1'
    elif name == 'studioos-updater':
        old = ('exec /data/data/com.termux/files/usr/bin/python -u '
               '/data/data/com.termux/files/home/router-apps/studioos/auto-update.py')
        directory = None
    else:
        old = ('exec /data/data/com.termux/files/usr/bin/env '
               'BROWSER_MCP_SOCKET=/data/data/com.termux/files/home/router-apps/browser-mcp/state/browser.sock '
               'BROWSER_MCP_CONFIG=/data/data/com.termux/files/home/router-apps/browser-mcp/profiles.json '
               'BROWSER_MCP_ORIGINS= BROWSER_MCP_SITE= '
               '/data/data/com.termux/files/usr/bin/bash '
               '/data/data/com.termux/files/home/router-apps/browser-mcp/run.sh --socket')
        directory = None
    result = [{'target': 'run', 'old': old, 'new': "exec '" + str(entrypoint) + "'"}]
    if directory:
        # Do not depend on an old mutable application directory remaining after
        # its code has been copied into a release. The private launcher sets cwd.
        result.append({'target': 'run', 'old': directory,
                       'new': ': # application cwd is selected by the private release'})
    return result


def _contained(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _resolve_asset(path, root, prefix_remap=None):
    """Resolve links inside one approved asset tree, remapping package links.

    Extracted Termux packages may use absolute PREFIX symlinks. Those can only
    refer to the matching file inside the copied package prefix, never the host.
    """
    root = Path(root).resolve()
    path = Path(path).absolute()
    for _ in range(40):
        path = Path(os.path.normpath(path))
        if not _contained(path, root):
            raise RuntimeError('Application asset escapes its approved tree')
        current = root
        parts = path.relative_to(root).parts
        for index, part in enumerate(parts):
            current /= part
            if current.is_symlink():
                target = Path(os.readlink(current))
                if target.is_absolute():
                    if prefix_remap and _contained(target, Path(prefix_remap[0])):
                        target = Path(prefix_remap[1]) / target.relative_to(prefix_remap[0])
                else:
                    target = current.parent / target
                path = target.joinpath(*parts[index + 1:])
                break
        else:
            return path
    raise RuntimeError('Application asset has cyclic symbolic links')


def _copy_tree(source, target, *, prefix_remap=None, excludes=()):
    """Copy only regular files and directories; internal links become files."""
    source = Path(source).resolve()
    target = Path(target)
    if target.exists() or target.is_symlink():
        raise RuntimeError('Application destination already exists')

    def copy_node(path, destination, ancestors):
        resolved = _resolve_asset(path, source, prefix_remap)
        metadata = resolved.stat()
        if stat.S_ISDIR(metadata.st_mode):
            if resolved in ancestors:
                raise RuntimeError('Application asset has a directory link cycle')
            destination.mkdir(mode=0o755)
            for member in sorted(resolved.iterdir(), key=lambda p: p.name):
                if member.name in excludes:
                    continue
                copy_node(member, destination / member.name, ancestors | {resolved})
        elif stat.S_ISREG(metadata.st_mode):
            shutil.copy2(resolved, destination)
        else:
            raise RuntimeError('Application asset is not a regular file or directory')

    copy_node(source, target, set())


def _copy_file(source, target, root):
    source = _resolve_asset(source, Path(root).resolve())
    if not source.is_file():
        raise RuntimeError('Required application source file is missing')
    shutil.copy2(source, target)


def _product_version(path):
    value = json.loads(Path(path).read_text())['version']
    if not isinstance(value, str) or not re.fullmatch(r'v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?', value):
        raise RuntimeError('Application has no valid product version')
    return value if value.startswith('v') else 'v' + value


def validate_pth(site_packages):
    """Refuse venv path hooks that silently reintroduce the mutable base."""
    site_packages = Path(site_packages).resolve()
    for path in site_packages.glob('*.pth'):
        for line in path.read_text().splitlines():
            value = line.strip()
            if not value or value.startswith('#'):
                continue
            if value.startswith(('import ', 'import\t')):
                raise RuntimeError('Executable Python .pth hooks need an explicit compatibility review')
            if PurePosixPath(value).is_absolute() or re.match(r'^[A-Za-z]:', value):
                raise RuntimeError('Python .pth references an external runtime')
            resolved = (site_packages / value).resolve()
            if not _contained(resolved, site_packages):
                raise RuntimeError('Python .pth escapes the private site-packages')


def _native_files(root):
    result = []
    for path in Path(root).rglob('*'):
        if path.is_file():
            with path.open('rb') as stream:
                if stream.read(4) == b'\x7fELF':
                    result.append(path)
    return sorted(result)


def snapshot_application(name, destination, *, home, prefix, source=None):
    """Return a snapshot/launch plan; caller closes and checks native deps.

    The interpreter is not copied here. ``interpreter`` names its required
    private bin filename. ``nativeFiles`` must be added to the dependency walk,
    with ``libraryDirs`` as additional approved search paths. No fallback to the
    shared PREFIX is needed at runtime once that walk is complete.
    """
    if name not in APP_NAMES:
        raise RuntimeError('Unsupported application snapshot')
    home, prefix, destination = Path(home), Path(prefix), Path(destination)
    if not destination.is_dir() or destination.is_symlink():
        raise RuntimeError('Controller must provide an empty regular release directory')
    source_root = Path(source) if source is not None else home / 'router-apps' / ('studioos' if name == 'studioos-updater' else name)
    current = (source_root / 'current').resolve() if (source_root / 'current').exists() else source_root.resolve()
    if not _contained(current, source_root.resolve()):
        raise RuntimeError('Application current points outside its application root')
    app = destination / 'app'
    app.mkdir(mode=0o755)
    result = {'runtimeKind': 'node', 'interpreter': 'node', 'launchEnvironment': {},
              'externalDataPaths': [], 'cwd': 'app', 'nice': 0}

    if name == 'pairdrop':
        for member in ('server', 'public', 'node_modules'):
            _copy_tree(current / member, app / member, excludes=('__pycache__',))
        for member in ('package.json', 'package-lock.json', 'LICENSE', 'UPSTREAM_COMMIT', 'LOCAL_OVERLAY'):
            if (current / member).exists():
                _copy_file(current / member, app / member, current)
        result.update(appVersion=_product_version(app / 'package.json'), entry='app/server/index.js', args=[])
        result['externalDataPaths'] = [home / 'router-data/pairdrop']

    elif name == 'studioos-updater':
        # The updater is separate from the StudioOS application current link.
        _copy_file(source_root / 'auto-update.py', app / 'auto-update.py', source_root)
        checksum = hashlib.sha256((app / 'auto-update.py').read_bytes()).hexdigest()
        result.update(runtimeKind='python', interpreter='python' + PYTHON_VERSION,
                      appVersion='v0.1.0+sha.' + checksum[:12], entry='app/auto-update.py', args=[])
        (destination / 'lib').mkdir(exist_ok=True, mode=0o755)
        _copy_tree(prefix / 'lib' / ('python' + PYTHON_VERSION), destination / 'lib' / ('python' + PYTHON_VERSION),
                   excludes=('site-packages', '__pycache__'))
        result['launchEnvironment'].update(PYTHONHOME='$HERE', PYTHONPATH='',
            PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', PYTHONNOUSERSITE='1')
        result['externalDataPaths'] = [home / 'router-apps/studioos']

    elif name == 'searxng':
        version = (current / 'UPSTREAM_VERSION').read_text().strip()
        if not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise RuntimeError('SearXNG has no valid upstream product version')
        result.update(runtimeKind='python', interpreter='python' + PYTHON_VERSION,
                      appVersion='v' + version, entry='app/launcher/serve.py', args=[], nice=10)
        (app / 'source').mkdir(mode=0o755)
        _copy_tree(current / 'searx', app / 'source/searx', excludes=('__pycache__',))
        for member in ('UPSTREAM_VERSION', 'UPSTREAM_COMMIT'):
            if (current / member).exists():
                _copy_file(current / member, app / 'source' / member, current)
        launcher = app / 'launcher'
        launcher.mkdir(mode=0o755)
        for member in ('serve.py', 'router_search.py'):
            _copy_file(source_root / member, launcher / member, source_root)
        packages = current / 'venv/lib' / ('python' + PYTHON_VERSION) / 'site-packages'
        validate_pth(packages)
        _copy_tree(packages, app / 'site-packages', excludes=('__pycache__',))
        stdlib = prefix / 'lib' / ('python' + PYTHON_VERSION)
        (destination / 'lib').mkdir(exist_ok=True, mode=0o755)
        _copy_tree(stdlib, destination / 'lib' / ('python' + PYTHON_VERSION),
                   excludes=('site-packages', '__pycache__'))
        result['launchEnvironment'].update(
            PYTHONHOME='$HERE', PYTHONPATH='$HERE/app/source:$HERE/app/site-packages:$HERE/app/launcher',
            PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', PYTHONNOUSERSITE='1')
        result['externalDataPaths'] = [home / 'router-data/searxng']

    else:
        for path in sorted(current.glob('*.mjs')):
            if path.resolve().suffix != '.mjs':
                raise RuntimeError('Unexpected Browser MCP application link')
            _copy_file(path, app / path.name, current)
        for member in ('package.json', 'package-lock.json'):
            _copy_file(current / member, app / member, current)
        _copy_tree(current / 'node_modules', app / 'node_modules', excludes=('__pycache__',))
        runtime = current / 'runtime' / str(prefix).lstrip('/')
        _copy_tree(runtime, destination / 'browser-runtime', prefix_remap=(prefix, runtime))
        state = source_root / 'state'
        result.update(appVersion=_product_version(app / 'package.json'), entry='app/server.mjs', args=['--socket'], nice=8)
        result['launchEnvironment'].update(
            HOME=str(state), TMPDIR=str(state), XDG_RUNTIME_DIR=str(state),
            XDG_CACHE_HOME=str(state / 'cache'), XDG_CONFIG_HOME=str(state / 'config'),
            XDG_DATA_DIRS='$HERE/browser-runtime/share',
            BROWSER_MCP_EXECUTABLE='$HERE/browser-runtime/lib/chromium/headless_shell',
            BROWSER_MCP_SOCKET=str(state / 'browser.sock'),
            BROWSER_MCP_CONFIG=str(source_root / 'profiles.json'),
            BROWSER_MCP_ORIGINS='', BROWSER_MCP_SITE='',
            PLAYWRIGHT_BROWSERS_PATH=str(state),
            LD_LIBRARY_PATH='$HERE/browser-runtime/lib:$HERE/lib')
        if (destination / 'browser-runtime/etc/fonts').is_dir():
            result['launchEnvironment']['FONTCONFIG_PATH'] = '$HERE/browser-runtime/etc/fonts'
        result['externalDataPaths'] = [state, source_root / 'profiles.json']

    native = _native_files(app)
    for member in (destination / 'lib' / ('python' + PYTHON_VERSION), destination / 'browser-runtime'):
        if member.is_dir():
            native += _native_files(member)
    result['nativeFiles'] = sorted(set(native))
    result['executableFiles'] = [path.relative_to(destination).as_posix()
                                 for path in result['nativeFiles'] if path.stat().st_mode & 0o111]
    result['libraryDirs'] = sorted({path.parent for path in result['nativeFiles']})
    result['assetRoots'] = [app]
    for member in (destination / 'lib' / ('python' + PYTHON_VERSION), destination / 'browser-runtime'):
        if member.is_dir():
            result['assetRoots'].append(member)
    return result
