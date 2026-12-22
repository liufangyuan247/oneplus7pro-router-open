#!/data/data/com.termux/files/usr/bin/python
"""Fixed-service release transactions. No package installation or maintainer scripts.

The preparer runs with a read-only Termux base, zero capabilities and no-new-privs.
Only the root controller can seal releases and switch service pointers.
"""
import argparse
import datetime
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import time
import urllib.parse
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_services import EXTRA_SPECS, snapshot_resources
from app_runtime import APP_SPECS, snapshot_application
from state_approvals import require_approval, install_report

ROOT = Path('/data/local/router-releases')
BASE = Path('/data/data/com.termux/files/usr')
HOME = Path('/data/data/com.termux/files/home')
SERVICES = HOME / 'router-stack/services'
SCRIPT = Path(__file__).resolve()
CONTROLLER = SCRIPT.parent.parent
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
SPECS = {
    'browser-mcp': {'binary': 'node', 'args': ['--version']},
    'rclone': {'binary': 'rclone', 'args': ['version'], 'package': 'rclone', 'port': 5572},
    'qbittorrent': {'binary': 'qbittorrent-nox', 'args': ['--version'], 'package': 'qbittorrent-nox', 'port': 8080},
    'openlist': {'binary': 'openlist', 'args': ['version'], 'repo': 'OpenListTeam/OpenList', 'port': 5244},
    'mihomo': {'binary': 'mihomo', 'args': ['-v'], 'repo': 'MetaCubeX/mihomo', 'port': 9091},
    'cpa': {'binary': 'cli-proxy-api', 'args': ['--version'], 'port': 8317},
    'cpa-usage-keeper': {'binary': 'cpa-usage-keeper', 'args': ['--version'], 'port': 8320},
}
SPECS.update(EXTRA_SPECS)
SPECS.update({name: dict(spec, kind='python' if spec['runtimePackage'] == 'python' else 'node') for name, spec in APP_SPECS.items()})
SYSTEM_LIBS = {'libc.so', 'libm.so', 'libdl.so', 'liblog.so', 'libandroid.so', 'libstdc++.so'}
TERMINAL = {'SUCCEEDED', 'UP_TO_DATE', 'ROLLED_BACK', 'FAILED', 'RECOVERED', 'ADOPTED', 'VERIFIED'}


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {} if default is None else default


def durable(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    temporary = path.with_name(path.name + '.new-' + uuid.uuid4().hex)
    with temporary.open('w') as stream:
        os.chmod(temporary, 0o644)
        json.dump(data, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def command(args, *, cwd=None, env=None, timeout=90, accepted=(0,)):
    result = subprocess.run(list(map(str, args)), cwd=cwd, env=env, capture_output=True, timeout=timeout)
    if result.returncode not in accepted:
        # Output belongs in the protected worker log, never a public task file.
        for output in (result.stdout, result.stderr):
            if output:
                sys.stderr.write(output.decode(errors='replace')[-12000:])
        raise RuntimeError(Path(str(args[0])).name + ' failed (exit ' + str(result.returncode) + '); see private job log')
    return result.stdout.decode(errors='replace')


def task_state(name, **changes):
    path = ROOT / name / 'task.json'
    data = read(path)
    data.update(changes, updatedAt=now())
    if changes.get('phase') in TERMINAL:
        data.update(running=False, finishedAt=now())
    durable(path, data)
    return data


def manifest(name, pointer='current'):
    link = ROOT / name / pointer
    if not link.is_symlink():
        return {}
    target = link.resolve()
    if target.parent != ROOT / name / 'releases' or not re.fullmatch('[a-f0-9]{32}', target.name):
        raise RuntimeError('Invalid release pointer')
    return read(target / 'manifest.json')


def pointer(name, value, label='current'):
    if not re.fullmatch('[a-f0-9]{32}', value):
        raise RuntimeError('Invalid release ID')
    parent = ROOT / name
    target = parent / 'releases' / value
    if not target.is_dir() or target.is_symlink():
        raise RuntimeError('Release is missing')
    temporary = parent / ('.' + label + '-' + uuid.uuid4().hex)
    temporary.symlink_to('releases/' + value)
    os.replace(temporary, parent / label)
    fd = os.open(parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def package_version(package, candidate=False, *, env=None):
    if not candidate:
        return command([BASE / 'bin/dpkg-query', '-W', '-f=${Version}', package]).strip()
    text = command([BASE / 'bin/apt-cache', 'policy', package], env=env)
    match = re.search(r'^\s*Candidate:\s*(\S+)', text, re.M)
    if not match or match[1] == '(none)':
        raise RuntimeError('No package candidate: ' + package)
    return match[1]


def runtime_version(binary, name, env=None, version_hint=None):
    spec = SPECS[name]
    if spec.get('appRuntime') and name != 'browser-mcp':
        return read(Path(binary).parent / 'app-plan.json')['appVersion']
    if spec.get('skipVersionCommand'):
        return 'v0.1.0+sha.' + digest(Path(binary).parent / 'bin' / spec['binary'])[:12]
    text = command([binary, *SPECS[name]['args']], env=env, accepted=(0, 2))
    if name == 'openlist':
        product = re.search(r'^Version:\s*(\S+)', text, re.M)
        if not product: raise RuntimeError('Candidate did not report its product version')
        text = product[1]
    elif name == 'cpa':
        if 'Version:' not in text:
            raise RuntimeError('Candidate did not report its product version')
        text = text.split('Version:', 1)[-1]
    match = re.search(r'v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)', text)
    if not match:
        if spec.get('versionFallback') == 'package':
            version = version_hint or package_version(spec['package'])
            match = re.search(r'v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)', version)
            if match: return 'v' + match[1]
        raise RuntimeError('Candidate did not report a valid version')
    return 'v' + match[1]


def needed(path):
    # Android 11's readelf cannot read some modern Go section tables. Resolve
    # dependencies from the ELF program headers used by the loader itself.
    with Path(path).open('rb') as source:
        header = source.read(64)
        if len(header) != 64 or header[:6] != b'\x7fELF\x02\x01' or struct.unpack_from('<H', header, 18)[0] != 183:
            raise RuntimeError('Candidate must be a little-endian ARM64 ELF')
        offset = struct.unpack_from('<Q', header, 32)[0]
        entry_size, count = struct.unpack_from('<HH', header, 54)
        # The Python development subtree also contains ARM64 relocatable
        # objects. They have no loader dependency table and are not executed.
        if count == 0 and entry_size in (0, 56):
            return []
        if entry_size != 56 or count > 1024:
            raise RuntimeError('Invalid ELF program headers')
        source.seek(offset)
        program = [struct.unpack('<IIQQQQQQ', source.read(56)) for _ in range(count)]
        dynamics = [p for p in program if p[0] == 2]
        dependencies, string_table, string_size = [], None, None
        for dynamic in dynamics:
            if dynamic[5] > 16 * 1024 * 1024 or dynamic[5] % 16:
                raise RuntimeError('Invalid ELF dynamic table')
            source.seek(dynamic[2])
            for _ in range(dynamic[5] // 16):
                tag, value = struct.unpack('<qQ', source.read(16))
                if tag == 0: break
                if tag == 1: dependencies.append(value)
                if tag == 5: string_table = value
                if tag == 10: string_size = value
        if not dependencies: return []
        if string_table is None or string_size is None or string_size > 64 * 1024 * 1024:
            raise RuntimeError('Invalid ELF string table')
        segment = next((p for p in program if p[0] == 1 and p[3] <= string_table and string_table + string_size <= p[3] + p[5]), None)
        if segment is None: raise RuntimeError('ELF string table is not in a load segment')
        source.seek(segment[2] + string_table - segment[3])
        strings = source.read(string_size)
        result = []
        for index in dependencies:
            end = strings.find(b'\0', index)
            if index >= len(strings) or end == -1: raise RuntimeError('Invalid ELF dependency name')
            result.append(strings[index:end].decode('ascii'))
        return result


def confined_member(name):
    path = Path(name)
    return not path.is_absolute() and bool(path.parts) and '..' not in path.parts


def private_apt_environment(work, *, official=False):
    """Keep fresh signed indexes, caches and logs inside this preparation job."""
    work = Path(work)
    apt = work / 'apt'
    for member in ('lists/partial', 'cache/archives/partial', 'state', 'log', 'sources.list.d'):
        (apt / member).mkdir(parents=True)
    source_list = BASE / 'etc/apt/sources.list'
    source_parts = BASE / 'etc/apt/sources.list.d'
    if official:
        # Only substitute known Termux repository roots. Preserve suites,
        # components, signed-by options and every unrelated repository.
        def official_url(match):
            raw = match.group(0)
            value = urllib.parse.urlsplit(raw)
            repo = value.path.rstrip('/').rsplit('/', 1)[-1]
            if (repo in ('termux-main', 'termux-root', 'termux-x11')
                    and not value.username and not value.password
                    and not value.query and not value.fragment):
                return 'https://packages.termux.dev/apt/' + repo
            return raw
        def copy_source(source, target):
            text = re.sub(r'https?://[^\s\"<>]+', official_url, source.read_text())
            target.write_text(text)
        if source_list.is_file():
            copy_source(source_list, apt / 'sources.list')
        else:
            (apt / 'sources.list').write_text('')
        if source_parts.is_dir():
            for source in sorted(source_parts.iterdir()):
                if source.is_file() and source.suffix in ('.list', '.sources'):
                    copy_source(source, apt / 'sources.list.d' / source.name)
        source_list, source_parts = apt / 'sources.list', apt / 'sources.list.d'
    values = {
        'Dir::Etc::parts': '-', 'Dir::Etc::main': '-',
        'Dir::Etc::sourcelist': source_list, 'Dir::Etc::sourceparts': source_parts,
        'Dir::Etc::trusted': BASE / 'etc/apt/trusted.gpg',
        'Dir::Etc::trustedparts': BASE / 'etc/apt/trusted.gpg.d',
        'Dir::State': apt / 'state', 'Dir::State::status': BASE / 'var/lib/dpkg/status',
        'Dir::State::lists': apt / 'lists',
        'Dir::Cache': apt / 'cache',
        'Dir::Cache::pkgcache': apt / 'cache/pkgcache.bin',
        'Dir::Cache::srcpkgcache': apt / 'cache/srcpkgcache.bin',
        'Dir::Cache::archives': apt / 'cache/archives', 'Dir::Log': apt / 'log',
        'Acquire::Languages': 'none', 'Acquire::Retries': '1',
        'Acquire::http::Timeout': '25', 'Acquire::https::Timeout': '25',
        'APT::Update::Error-Mode': 'any',
        'APT::Get::AllowUnauthenticated': 'false',
        'Acquire::AllowInsecureRepositories': 'false',
        'Acquire::AllowDowngradeToInsecureRepositories': 'false',
    }
    config = apt / 'apt.conf'
    config.write_text(''.join(key + ' ' + json.dumps(str(value)) + ';\n'
                              for key, value in values.items()))
    config.chmod(0o600)
    # APT_CONFIG is read before default configuration. Disabling main/parts
    # prevents system update hooks from being inherited in this sandbox.
    return dict(os.environ, APT_CONFIG=str(config))


def acquire_package_attempt(package, work, env, progress):
    """Resolve and download one complete closure from one immutable index set."""
    progress.update(stage='index', package=package)
    command([BASE / 'bin/apt-get', 'update', '--error-on=any'], env=env, timeout=180)
    pending, versions, debs = [package], {}, []
    extracted = work / 'packages-root'
    extracted.mkdir()
    while pending:
        name = pending.pop()
        if name in versions:
            continue
        if not re.fullmatch(r'[a-z0-9][a-z0-9+.-]*', name):
            raise RuntimeError('Invalid dependency package')
        progress.update(stage='resolve', package=name)
        version = package_version(name, True, env=env)
        metadata = command([BASE / 'bin/apt-cache', 'show', name + '=' + version], env=env)
        dependencies = []
        for line in metadata.splitlines():
            if line.startswith(('Depends:', 'Pre-Depends:')):
                for group in line.split(':', 1)[1].split(','):
                    alternatives = [re.sub(r'\s*\(.*', '', p).strip().split(':', 1)[0] for p in group.split('|')]
                    chosen = None
                    for alternative in alternatives:
                        try:
                            package_version(alternative, True, env=env)
                            chosen = alternative
                            break
                        except RuntimeError:
                            continue
                    if not chosen:
                        raise RuntimeError('Unresolved dependency: ' + name)
                    dependencies.append(chosen)
        versions[name] = version
        folder = work / ('download-' + name)
        folder.mkdir()
        progress.update(stage='download', package=name)
        command([BASE / 'bin/apt-get', 'download', name + '=' + version], cwd=folder, env=env, timeout=180)
        candidates = list(folder.glob('*.deb'))
        if len(candidates) != 1:
            raise RuntimeError('Unexpected package download result')
        deb = candidates[0]
        debs.append({'name': name, 'version': version, 'sha256': digest(deb)})
        command([BASE / 'bin/dpkg-deb', '-x', deb, extracted], timeout=60)
        pending.extend(dependencies)
        if len(versions) > 100:
            raise RuntimeError('Dependency closure is unexpectedly large')
    return extracted / str(BASE).lstrip('/'), debs


def acquire_packages(package, work):
    """Refresh private indexes and retry a whole closure, never shared packages."""
    progress = {'stage': 'index', 'package': package}
    for index, official in enumerate((False, True)):
        attempt = Path(work) / ('package-attempt-' + str(index))
        attempt.mkdir()
        try:
            env = private_apt_environment(attempt, official=official)
            return acquire_package_attempt(package, attempt, env, progress)
        except (RuntimeError, subprocess.TimeoutExpired):
            # A mirror can advertise an archive it has already deleted. Never
            # mix its partial extraction with the fallback's newer dependency set.
            if not official:
                print('Package source attempt failed; retrying a fresh private index from official Termux repositories',
                      file=sys.stderr, flush=True)
                continue
            (Path(work) / 'preparation-error.json').write_text(json.dumps({
                'kind': 'package-acquisition', **progress}))
            raise RuntimeError(package_preparation_error(work)) from None


def package_preparation_error(work):
    """Expose only fixed stages and validated package names, never APT output."""
    generic = '独立候选准备或检查失败，现有服务未切换；请查看发布任务日志'
    try:
        fd = os.open(Path(work) / 'preparation-error.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return generic
            error = json.load(stream)
        package = error.get('package', '')
        if error.get('kind') != 'package-acquisition' or not re.fullmatch(r'[a-z0-9][a-z0-9+.-]*', package):
            return generic
        stage = {'index': '软件源索引刷新', 'resolve': '依赖解析', 'download': '依赖包下载'}.get(error.get('stage'))
        return stage + '失败（' + package + '），已尝试私有索引和官方源；现有服务未切换' if stage else generic
    except (OSError, ValueError, TypeError, AttributeError):
        return generic


def download(url, path, expected=None):
    sha = hashlib.sha256()
    received = 0
    with HTTP.open(urllib.request.Request(url, headers={'User-Agent': 'Router-Release-Manager'}), timeout=30) as response, path.open('wb') as out:
        final = urllib.parse.urlsplit(response.geturl())
        if final.scheme != 'https':
            raise RuntimeError('HTTPS is required')
        while block := response.read(1024 * 1024):
            received += len(block)
            if received > 512 * 1024**2:
                raise RuntimeError('Release download is too large')
            sha.update(block)
            out.write(block)
    if not expected or sha.hexdigest() != expected.removeprefix('sha256:'):
        raise RuntimeError('Official release SHA256 verification failed')


def acquire_github(name, work):
    spec = SPECS[name]
    with HTTP.open('https://api.github.com/repos/' + spec['repo'] + '/releases/latest', timeout=20) as response:
        release = json.load(response)
    version = release['tag_name']
    if name == 'mihomo': wanted = 'mihomo-android-arm64-v8-' + version + '.gz'
    elif name == 'adguardhome': wanted = 'AdGuardHome_linux_arm64.tar.gz'
    else: wanted = 'openlist-linux-musl-arm64.tar.gz'
    asset = next((a for a in release['assets'] if a['name'] == wanted), None)
    if not asset:
        raise RuntimeError('Official ARM64 release asset is unavailable')
    archive = work / wanted
    download(asset['browser_download_url'], archive, asset.get('digest'))
    prefix = work / 'downloaded-prefix'
    (prefix / 'bin').mkdir(parents=True)
    target = prefix / 'bin' / spec['binary']
    if name == 'mihomo':
        with gzip.open(archive, 'rb') as source, target.open('wb') as out:
            shutil.copyfileobj(source, out)
    else:
        with tarfile.open(archive) as package:
            entries = [m for m in package if m.isfile() and confined_member(m.name) and Path(m.name).name == spec['binary']]
            if len(entries) != 1 or not 0 < entries[0].size < 256 * 1024**2:
                raise RuntimeError('Invalid executable in release archive')
            with package.extractfile(entries[0]) as source, target.open('wb') as out:
                shutil.copyfileobj(source, out)
    target.chmod(0o755)
    return prefix, [{'name': spec['repo'], 'version': version, 'sha256': digest(archive)}]


def bundle(name, source_prefix, destination, *, application_source=None):
    (destination / 'bin').mkdir(parents=True)
    (destination / 'lib').mkdir()
    binary = SPECS[name]['binary']
    shutil.copy2(source_prefix / 'bin' / binary, destination / 'bin' / binary)
    (destination / 'bin' / binary).chmod(0o755)
    directories = [source_prefix / 'lib', source_prefix / 'lib/samba', source_prefix / 'lib/openssl-3']
    # Adoption snapshots the installed closure. A downloaded closure may only use
    # Android system libraries, never silently fall back to a mutable base library.
    pending, copied, sources = [destination / 'bin' / binary], set(), {}
    resource_files = snapshot_resources(SPECS[name], source_prefix, destination, pending)
    directories.extend(sorted({(source_prefix / relative).parent for relative in resource_files}))
    approved_roots = [source_prefix.resolve()]
    application = None
    if SPECS[name].get('appRuntime') and name != 'browser-mcp':
        application = snapshot_application(name, destination, home=HOME, prefix=source_prefix, source=application_source)
        pending.extend(application['nativeFiles'])
        directories.extend(application['libraryDirs'])
        approved_roots.extend(path.resolve() for path in application['assetRoots'])
        plan = {key: application[key] for key in ('runtimeKind', 'appVersion', 'entry', 'args', 'cwd', 'launchEnvironment', 'nice', 'executableFiles') if key in application}
        (destination / 'app-plan.json').write_text(json.dumps(plan))
    if name == 'browser-mcp':
        from browser_release import browser_assets
        folders, binaries = browser_assets(HOME, BASE, destination)
        directories[:0] = folders
        pending.extend(binaries)
        approved_roots.extend(path.resolve() for path in folders)
    if name == 'qbittorrent':
        for path in (source_prefix / 'lib/qt-6/plugins/platforms').glob('libqoffscreen.so'):
            target = destination / 'plugins/platforms' / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            pending.append(target)
    for module_dir in ['ossl-modules', 'ossl-modules-3']:
        for path in (source_prefix / 'lib' / module_dir).glob('*.so'):
            target = destination / module_dir / path.name
            target.parent.mkdir(exist_ok=True)
            shutil.copy2(path, target)
            pending.append(target)
    while pending:
        for library in needed(pending.pop()):
            if library in SYSTEM_LIBS or library in copied:
                continue
            if not re.fullmatch(r'[A-Za-z0-9_.+-]+', library):
                raise RuntimeError('Invalid dynamic library name')
            source = None
            for directory in directories:
                entry = directory / library
                if entry.is_symlink():
                    link = os.readlink(entry)
                    if link.startswith(str(BASE) + '/') and source_prefix != BASE:
                        entry = source_prefix / Path(link).relative_to(BASE)
                if entry.is_file():
                    if not any(entry.resolve().is_relative_to(root) for root in approved_roots):
                        raise RuntimeError('Dependency escapes its source runtime')
                    source = entry
                    break
            if source is None:
                if any((Path(d) / library).is_file() for d in ['/system/lib64', '/apex/com.android.runtime/lib64/bionic', '/vendor/lib64']):
                    continue
                raise RuntimeError('Incomplete private runtime: ' + library)
            target = destination / 'lib' / library
            shutil.copy2(source, target, follow_symlinks=True)
            target.chmod(0o644)
            copied.add(library)
            sources[source.resolve()] = library
            pending.append(target)
    # dlopen/public Android dependencies may ask for an unversioned name even
    # though DT_NEEDED uses the SONAME (e.g. libz.so versus libz.so.1). Snapshot
    # matching aliases as regular files; never preserve links into the base.
    for directory in directories:
        for alias in directory.glob('*.so'):
            source = alias
            if alias.is_symlink():
                link = os.readlink(alias)
                if link.startswith(str(BASE) + '/') and source_prefix != BASE:
                    source = source_prefix / Path(link).relative_to(BASE)
            if alias.is_symlink() and source.resolve() in sources:
                target = destination / 'lib' / alias.name
                if not target.exists():
                    shutil.copy2(destination / 'lib' / sources[source.resolve()], target)
                    target.chmod(0o644)
    wrapper = '''#!/system/bin/sh
set -eu
HERE=$(/system/bin/dirname "$(/system/bin/readlink -f "$0")")
unset LD_PRELOAD TERMUX_EXEC__PROC_SELF_EXE LD_LIBRARY_PATH
export LD_LIBRARY_PATH="$HERE/lib"
export QT_PLUGIN_PATH="$HERE/plugins"
export QT_QPA_PLATFORM_PLUGIN_PATH="$HERE/plugins/platforms"
if [ -d "$HERE/ossl-modules" ]; then export OPENSSL_MODULES="$HERE/ossl-modules"; fi
if [ -d "$HERE/ossl-modules-3" ]; then export OPENSSL_MODULES="$HERE/ossl-modules-3"; fi
exec /system/bin/sh -c 'exec "$@"' sh "$HERE/bin/BINARY" "$@"
'''.replace('BINARY', binary)
    if application:
        def shell_value(value):
            return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('`', '\\`').replace('$', '\\$').replace('\\$HERE', '$HERE') + '"'
        lines = wrapper[:wrapper.index('exec /system/bin/sh -c')].splitlines()
        lines += ['unset NODE_PATH PYTHONPATH PYTHONHOME', 'export PATH="$HERE/bin:/system/bin:/system/xbin:/vendor/bin"']
        for key, value in application['launchEnvironment'].items():
            if not re.fullmatch('[A-Z_][A-Z0-9_]*', key): raise RuntimeError('Invalid application environment key')
            lines.append('export ' + key + '=' + shell_value(value))
        lines += ['cd "$HERE/' + application['cwd'] + '"', 'umask 077', 'ulimit -c 0']
        program = ['"$HERE/bin/' + binary + '"', '"$HERE/' + application['entry'] + '"']
        program += [shell_value(value) for value in application['args']]
        if application.get('nice'):
            program = ['/system/bin/nice', '-n', str(application['nice']), *program]
        lines.append('exec ' + ' '.join(program))
        wrapper = '\n'.join(lines) + '\n'
    (destination / 'run').write_text(wrapper)
    (destination / 'run').chmod(0o755)
    return copied


def rc(endpoint, body=None):
    request = urllib.request.Request('http://127.0.0.1:5572/' + endpoint, data=json.dumps(body or {}).encode(), headers={'Content-Type': 'application/json'})
    with HTTP.open(request, timeout=5) as response:
        return json.load(response), response.headers.get('X-Rclone-Jobid')


def aria_rpc(method):
    secret = ''
    for line in (HOME / 'router-data/aria2/aria2.conf').read_text().splitlines():
        if line.startswith('rpc-secret='):
            secret = line.partition('=')[2]
            break
    request = urllib.request.Request('http://127.0.0.1:6800/jsonrpc',
        data=json.dumps({'jsonrpc': '2.0', 'id': 'release', 'method': method,
                         'params': ['token:' + secret] if secret else []}).encode(),
        headers={'Content-Type': 'application/json'})
    with HTTP.open(request, timeout=5) as response:
        body = json.load(response)
    if 'error' in body or not isinstance(body.get('result'), dict):
        raise RuntimeError('Aria2 task status could not be verified')
    return body['result']


def samba_idle_text(text, share_roots=()):
    rows = []
    saw_heading = False
    for original in text.splitlines():
        line = original.strip()
        if not line: continue
        if line in ('No locked files', 'No locked files.'):
            saw_heading = True
            continue
        if line == 'Locked files:' or line.startswith('Pid ') or set(line) == {'-'}:
            saw_heading = True
            continue
        if not re.match(r'^\d+\s+\d+\s+\S+\s+0x[0-9a-fA-F]+\s+\S+\s+\S+\s+(?:yes|no)\s+', line):
            raise RuntimeError('Samba file activity output could not be verified')
        rows.append(line)
    if not saw_heading:
        raise RuntimeError('Samba file activity output is incomplete')
    for row in rows:
        fields = row.split(None, 7)
        # Explorer's root-directory change notification is not a file transfer.
        # Only the literal POSIX directory "." is exempt, even with spaced paths.
        match = re.search(r'\s+\.\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+[A-Z][a-z]{2}\s+\d+\s+\d\d:\d\d:\d\d\s+\d{4}$', fields[7])
        root_notification = False
        if fields[4] == 'RDONLY' and match:
            candidate_path = Path(fields[7][:match.start()].strip())
            for directory in share_roots:
                try:
                    if candidate_path.is_absolute() and candidate_path.is_dir() and os.path.samefile(candidate_path, directory):
                        root_notification = True
                except OSError:
                    pass
        if not root_notification:
            raise RuntimeError('Samba has open files; wait until clients finish')


def require_idle(name):
    if name == 'aria2':
        if int(aria_rpc('aria2.getGlobalStat').get('numActive', '-1')) != 0:
            raise RuntimeError('Aria2 has active downloads; migration cannot interrupt them')
        return
    if name == 'pairdrop':
        data = HOME / 'router-data/pairdrop/mailbox'
        if any(data.rglob('*.part')):
            raise RuntimeError('Transfer station has an unfinished upload; wait until idle')
        return
    if name == 'samba':
        runtime = CONTROLLER / 'bin/router-release-runtime'
        current = manifest(name)
        args = [runtime, 'samba', '--status'] if current and runtime.exists() else [BASE / 'bin/smbstatus', '--locks', '--numeric', '--configfile=/data/adb/router-samba/smb.conf']
        env = dict(os.environ, LANG='C', LC_ALL='C')
        for key in ('LD_PRELOAD', 'LD_LIBRARY_PATH'): env.pop(key, None)
        result = subprocess.run(list(map(str, args)), env=env, capture_output=True, timeout=15)
        if result.returncode or result.stderr.strip():
            raise RuntimeError('Samba file activity could not be verified')
        share_roots = []
        for line in Path('/data/adb/router-samba/smb.conf').read_text().splitlines():
            match = re.match(r'^\s*path\s*=\s*(/[^\r\n]+?)\s*$', line, re.I)
            if match and '%' not in match[1] and Path(match[1]).is_dir(): share_roots.append(Path(match[1]))
        samba_idle_text(result.stdout.decode(errors='replace'), share_roots)
        return
    if name != 'rclone':
        return
    data, own = rc('job/list')
    jobs = data.get('runningIds', data.get('jobids', []))
    for job in jobs:
        if str(job) == str(own):
            continue
        try:
            status, _ = rc('job/status', {'jobid': job})
        except urllib.error.HTTPError as error:
            if error.code == 500 and 'job not found' in error.read(4096).decode(errors='replace').lower():
                continue
            raise
        if not status.get('finished', False):
            raise RuntimeError('Rclone has an unfinished task; no service change was made')
    stats, _ = rc('core/stats')
    if stats.get('transferring') or stats.get('checking'):
        raise RuntimeError('Rclone is transferring or checking files; wait until idle')


def preflight(name, release, work, version_hint=None):
    value = runtime_version(release / 'run', name, version_hint=version_hint)
    if SPECS[name].get('appRuntime') and name != 'browser-mcp':
        from preflight_services import check_application
        check_application(name, release, work, BASE)
        return value
    if name in ('aria2', 'caddy'):
        from preflight_services import check_binary
        check_binary(name, release, work)
        return value
    if name not in ('rclone', 'qbittorrent'):
        return value
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    if name == 'rclone':
        config = work / 'empty.conf'
        config.write_text('')
        args = ['rcd', '--config=' + str(config), '--rc-addr=127.0.0.1:' + str(port), '--rc-no-auth']
        endpoint = '/core/version'
    else:
        config = work / 'profile/qBittorrent/config/qBittorrent.conf'
        config.parent.mkdir(parents=True)
        config.write_text('[Preferences]\nWebUI\\Address=127.0.0.1\nWebUI\\LocalHostAuth=false\n')
        args = ['--profile=' + str(work / 'profile'), '--webui-port=' + str(port), '--confirm-legal-notice']
        endpoint = '/api/v2/app/version'
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    with (work / 'preflight.log').open('wb') as log:
        process = subprocess.Popen([str(release / 'run'), *args], env=env, stdout=log, stderr=log)
        try:
            for _ in range(40):
                if process.poll() is not None:
                    raise RuntimeError('Private candidate exited during preflight')
                try:
                    req = urllib.request.Request('http://127.0.0.1:' + str(port) + endpoint, data=b'{}' if name == 'rclone' else None)
                    with HTTP.open(req, timeout=2) as response:
                        if response.status == 200:
                            return value
                except OSError:
                    pass
                time.sleep(.25)
            raise RuntimeError('Private candidate readiness failed')
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def prepare(name, identity):
    os.nice(15)
    if hasattr(os, 'sched_setaffinity'):
        os.sched_setaffinity(0, {0, 1, 2, 3})
    if os.environ.get('ROUTER_PREPARER_SANDBOX') != '1' or not os.statvfs(BASE).f_flag & os.ST_RDONLY:
        raise RuntimeError('Bundle preparation requires a read-only private mount namespace')
    if os.geteuid() == 0:
        raise RuntimeError('Bundle preparer must not run as root')
    job = ROOT / 'jobs' / identity
    task = read(job / 'request.json')
    if task['service'] != name or task['id'] != identity:
        raise RuntimeError('Job identity mismatch')
    if name == 'browser-mcp':
        from browser_release import prepare_browser
        return prepare_browser(sys.modules[__name__], task, job)
    packages = []
    source = BASE
    attestation = None
    application_source = None
    if task['action'] in ('import', 'check-import'):
        if name not in ('cpa', 'cpa-usage-keeper', 'router-admin', 'studioos-updater', 'pairdrop'):
            raise RuntimeError('This service does not accept custom executable imports')
        intake = HOME / '.stage/service-release-import' / name
        attestation = read(intake / 'manifest.json')
        if attestation.get('stateCompatibility') != 'bidirectional' or not re.fullmatch('[a-f0-9]{40}', attestation.get('upstreamCommit', '')):
            raise RuntimeError('Custom build requires source provenance and validated bidirectional state compatibility')
        if name in ('studioos-updater', 'pairdrop'):
            from application_import import extract_application
            application_source = extract_application(intake / 'source.tar.gz', job / 'import-app', attestation.get('sha256'))
        else:
            if digest(intake / 'binary') != attestation.get('sha256'):
                raise RuntimeError('Custom build checksum mismatch')
            source = job / 'import-prefix'
            (source / 'bin').mkdir(parents=True)
            shutil.copy2(intake / 'binary', source / 'bin' / SPECS[name]['binary'])
            (source / 'bin' / SPECS[name]['binary']).chmod(0o755)
        packages = [{'name': name, 'version': attestation['customVersion'], 'sha256': attestation['sha256']}]
    elif task['action'] in ('upgrade', 'check'):
        if SPECS[name].get('appRuntime'):
            source = BASE
        elif 'package' in SPECS[name]:
            source, packages = acquire_packages(SPECS[name]['package'], job)
        elif 'repo' in SPECS[name]:
            source, packages = acquire_github(name, job)
        else:
            raise RuntimeError('Custom builds require a verified operator artifact')
    elif task['action'] not in ('adopt', 'repack'):
        raise RuntimeError('Unsupported preparation action')
    if task['action'] == 'repack' and name not in ('rclone', 'qbittorrent'):
        raise RuntimeError('Only packaged service closures accept baseline repacking')
    release = job / 'bundle'
    release.mkdir()
    libraries = bundle(name, source, release, application_source=application_source)
    testdir = job / 'preflight'
    testdir.mkdir()
    version_hint = None
    if 'package' in SPECS[name]:
        package = SPECS[name]['package']
        version_hint = next((p['version'] for p in packages if p['name'] == package), None) or package_version(package)
    value = preflight(name, release, testdir, version_hint=version_hint)
    if attestation and value != attestation.get('customVersion'):
        raise RuntimeError('Custom executable version differs from its manifest')
    if 'package' in SPECS[name]:
        package = SPECS[name]['package']
        pkg = next((p['version'] for p in packages if p['name'] == package), None) or package_version(package)
    else:
        pkg = value
    files = {str(p.relative_to(release)): digest(p) for p in release.rglob('*') if p.is_file()}
    data = {'schemaVersion': 1, 'service': name, 'id': identity, 'version': value, 'packageVersion': pkg,
            'createdAt': now(), 'binary': 'bin/' + SPECS[name]['binary'], 'files': files,
            'packages': packages, 'privateLibraries': sorted(libraries), 'preparedWithReadOnlyBase': True}
    data['executableFiles'] = sorted(p.relative_to(release).as_posix() for p in release.rglob('*')
                                     if p.is_file() and p.stat().st_mode & 0o111)
    if attestation:
        data['buildInfo'] = attestation
    elif name in ('cpa', 'cpa-usage-keeper'):
        installed_build = read(HOME / 'router-data' / name / 'build-info.json')
        if installed_build.get('customVersion') == value:
            data['buildInfo'] = installed_build
    (release / 'manifest.json').write_text(json.dumps(data, ensure_ascii=False))
    print(json.dumps({'prepared': True, 'version': value, 'packageVersion': pkg, 'libraries': len(libraries)}), flush=True)


def verify_release(path, name, identity=None):
    if path.is_symlink() or not path.is_dir() or (path / 'manifest.json').is_symlink():
        raise RuntimeError('Invalid release directory')
    data = read(path / 'manifest.json')
    if data.get('service') != name or data.get('id') != (identity or path.name) or not data.get('preparedWithReadOnlyBase'):
        raise RuntimeError('Invalid release identity')
    for member in path.rglob('*'):
        if member.is_symlink() or not (member.is_file() or member.is_dir()):
            raise RuntimeError('Release may contain only regular files and directories')
    actual = {p.relative_to(path).as_posix() for p in path.rglob('*') if p.is_file() and p.relative_to(path).as_posix() not in ('manifest.json', 'verification.sha256')}
    if actual != set(data['files']):
        raise RuntimeError('Release inventory changed')
    if 'run' not in actual or data.get('binary') not in actual:
        raise RuntimeError('Release entrypoint is missing')
    if not isinstance(data.get('executableFiles', []), list) or not set(data.get('executableFiles', [])).issubset(actual):
        raise RuntimeError('Invalid release executable inventory')
    for relative, expected in data['files'].items():
        if not confined_member(relative) or (path / relative).is_symlink() or digest(path / relative) != expected:
            raise RuntimeError('Release file verification failed')
    return data


def seal(name, identity):
    source = ROOT / 'jobs' / identity / 'bundle'
    target = ROOT / name / 'releases' / identity
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    # Reject links before a privileged copy/chown can follow an external target.
    draft = read(source / 'manifest.json')
    if draft.get('id') != identity:
        raise RuntimeError('Unexpected draft identity')
    verify_release(source, name, identity)
    shutil.copytree(source, target, symlinks=True)
    target.chmod(0o755)
    target.parent.chmod(0o755)
    target.parent.parent.chmod(0o755)
    executable_files = set(draft.get('executableFiles', []))
    for p in target.rglob('*'):
        if p.is_symlink():
            raise RuntimeError('Release may not contain symbolic links')
        os.chown(p, 0, 0)
        executable = p.relative_to(target).as_posix() in executable_files
        p.chmod(0o755 if p.is_dir() or p.name == 'run' or p.parent.name == 'bin' or executable else 0o644)
    data = verify_release(target, name)
    checksums = [digest(target / relative) + '  ' + relative for relative in data['files']]
    checksums.append(digest(target / 'manifest.json') + '  manifest.json')
    (target / 'verification.sha256').write_text('\n'.join(checksums) + '\n')
    (target / 'verification.sha256').chmod(0o644)
    for p in target.rglob('*'):
        if p.is_file():
            with p.open('rb') as stream:
                os.fsync(stream.fileno())
    directories = [p for p in target.rglob('*') if p.is_dir()]
    for directory in [*sorted(directories, key=lambda p: len(p.parts), reverse=True), target, target.parent]:
        fd = os.open(directory, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
    return data


def service(action, name):
    if name == 'studioos-updater' and action == 'down':
        command([CONTROLLER / 'bin/router-release-sandbox', '--stop-idle-updater'], timeout=55)
        return
    command([BASE / 'bin/sv', '-w', '45', action, SERVICES / name], timeout=55)


def healthy(name, data, timeout=35):
    deadline = time.monotonic() + timeout
    while True:
        try:
            native = CONTROLLER / 'bin/router-release-sandbox'
            if native.exists():
                result = json.loads(command([native, '--check-service', name], timeout=12))
                if not result.get('ready'):
                    raise RuntimeError('Private service readiness check failed')
                if name == 'browser-mcp':
                    from browser_release import verify_browser
                    verify_browser(HOME / 'router-apps/browser-mcp/state/browser.sock', data['version'])
                return
            state = command([BASE / 'bin/sv', 'status', SERVICES / name], timeout=5)
            if not state.startswith('run:'):
                raise RuntimeError('Service is not running')
            pid = re.search(r'\(pid (\d+)\)', state).group(1)
            if name == 'mihomo':
                pid = (HOME / 'router-data/mihomo/supervised-core.pid').read_text().strip()
            executable = ROOT / name / 'releases' / data['id'] / data['binary']
            if not os.path.samefile('/proc/' + pid + '/exe', executable):
                raise RuntimeError('The service is not executing the selected private release')
            if name == 'browser-mcp':
                from browser_release import verify_browser
                verify_browser(HOME / 'router-apps/browser-mcp/state/browser.sock', data['version'])
                return
            if name == 'rclone':
                body, _ = rc('core/version')
                if data['version'].removeprefix('v').split('-')[0] not in body.get('version', ''):
                    raise RuntimeError('Wrong running Rclone version')
            else:
                endpoint = '/readyz' if name == 'cpa-usage-keeper' else '/version' if name == 'mihomo' else '/'
                request = urllib.request.Request('http://127.0.0.1:' + str(SPECS[name]['port']) + endpoint)
                if name == 'mihomo':
                    # Controller authentication is already handled by the admin loopback proxy.
                    request = urllib.request.Request('http://127.0.0.1:9090/mihomo-api/version')
                with HTTP.open(request, timeout=3) as response:
                    if response.status != 200:
                        raise RuntimeError('Readiness endpoint rejected request')
            return
        except Exception:
            if time.monotonic() >= deadline:
                raise RuntimeError('Service did not become ready')
            time.sleep(.5)


def recover_one(name, migration=None):
    """A pending transaction must be recovered by the independent root watchdog."""
    journal = ROOT / name / 'pending.json'
    if not journal.exists():
        return False
    data = read(journal)
    if migration and data.get('phase') == 'migration-prepared' and data.get('migration') == migration:
        return False
    raise RuntimeError('上次发布尚未恢复，独立守护器处理完成前禁止再次发布')


def switch(name, candidate, migration=None):
    current = manifest(name)
    if not current:
        raise RuntimeError('Service must be adopted before activation')
    verify_release(ROOT / name / 'releases' / current['id'], name)
    verify_release(ROOT / name / 'releases' / candidate['id'], name)
    require_approval(ROOT, name, current, candidate)
    require_idle(name)
    before = current['id']
    transaction = ROOT / name / 'pending.json'
    def journal(phase):
        record = {'service': name, 'old': before, 'new': candidate['id'], 'phase': phase}
        if migration:
            record['migration'] = migration
        durable(transaction, record)
    journal('prepared')
    try:
        task_state(name, phase='SWITCHING', message='正在切换独立版本')
        service('down', name)
        pointer(name, candidate['id'])
        journal('switched')
        service('up', name)
        healthy(name, candidate)
    except BaseException as error:
        if migration:
            task_state(name, phase='RECOVERING', running=True, ok=False, error=str(error)[:500], message='迁移未就绪，等待独立恢复器还原并验证原启动方式')
            raise
        # If even stopping/restoring fails, retain the durable journal so the
        # independent Android watchdog can finish recovery. Never mark success.
        try:
            service('down', name)
            pointer(name, before)
            service('up', name)
            healthy(name, current)
        except BaseException as recovery_error:
            raise RuntimeError('候选失败且即时回退未完成，已保留恢复记录：' + str(recovery_error)) from error
        transaction.unlink()
        task_state(name, phase='ROLLED_BACK', ok=False, error=str(error)[:500], version=current['version'], message='候选未就绪，已恢复并验证原版本')
        raise
    if before != candidate['id']:
        pointer(name, before, 'previous')
    journal('committed')
    if migration:
        durable(ROOT / name / 'migration-state.json', {'isolated': True, 'migrationRolledBack': False,
                'baseline': candidate['id'], 'migrationId': migration.get('id')})
    task_state(name, phase='SUCCEEDED', ok=True, version=candidate['version'], message='独立版本已切换并通过就绪验证')
    transaction.unlink()


def worker(name, identity, inherited):
    os.umask(0o077)
    job = ROOT / 'jobs' / identity
    task = read(job / 'request.json')
    try:
        recover_one(name, migration=task.get('migration'))
        if task['action'] == 'rollback':
            data = manifest(name, 'previous')
            if not data:
                raise RuntimeError('No isolated release rollback point is available')
            switch(name, data)
            return
        if task['action'] == 'activate':
            switch(name, manifest(name), migration=task.get('migration'))
            return
        if task['action'] == 'promote':
            selected = task.get('selected', '')
            if not re.fullmatch('[a-f0-9]{32}', selected):
                raise RuntimeError('Invalid sealed candidate ID')
            candidate = verify_release(ROOT / name / 'releases' / selected, name)
            switch(name, candidate)
            return
        task_state(name, phase='PREPARING', message='在只读底座中准备独立运行环境')
        with (job / 'preparer.private.log').open('wb') as log:
            sandbox = CONTROLLER / 'bin/router-release-sandbox'
            if name == 'browser-mcp' and (ROOT / 'bin/browser-release-sandbox').exists():
                sandbox = ROOT / 'bin/browser-release-sandbox'
            process = subprocess.Popen([str(sandbox), name, identity], stdout=log, stderr=log, start_new_session=True)
            try:
                code = process.wait(timeout=900)
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if code:
            raise RuntimeError(package_preparation_error(job))
        candidate = seal(name, identity)
        current = manifest(name)
        if task['action'] in ('check', 'check-import'):
            task_state(name, phase='VERIFIED', ok=True, version=candidate['version'], message='候选与独立依赖已通过准备检查，运行中的版本未切换')
            return
        if task['action'] == 'adopt':
            if current:
                raise RuntimeError('Service is already adopted')
            pointer(name, identity)
            pointer(name, identity, 'baseline')
            durable(ROOT / name / 'migration-state.json', {'isolated': False, 'baseline': identity,
                                                          'migrationRequired': True})
            task_state(name, phase='ADOPTED', ok=True, version=candidate['version'], message='当前版本已封存为独立发布，服务未重启')
            return
        if task['action'] == 'repack':
            binary = candidate['binary']
            if not current or current['version'] != candidate['version'] or current['files'].get(binary) != candidate['files'].get(binary):
                raise RuntimeError('Repacking may not change the active executable or product version')
            baseline = manifest(name, 'baseline')
            switch(name, candidate)
            if baseline.get('id') == current['id']:
                pointer(name, candidate['id'], 'baseline')
                # Retain the old closure for forensics, but do not offer a
                # known incomplete closure as an ordinary rollback target.
                previous = ROOT / name / 'previous'
                if previous.is_symlink():
                    os.replace(previous, ROOT / name / 'baseline-before-repack')
            return
        if current and candidate['packageVersion'] == current['packageVersion'] and candidate['files'] == current['files']:
            task_state(name, phase='UP_TO_DATE', ok=True, version=current['version'], message='没有新的可用版本')
            return
        switch(name, candidate)
    except BaseException as error:
        if read(ROOT / name / 'task.json').get('phase') not in ('ROLLED_BACK', 'RECOVERING'):
            task_state(name, phase='FAILED', ok=False, error=str(error)[:500], message='升级未完成，当前版本保持或等待启动恢复')
    finally:
        os.close(inherited)


def start(action, name, *, inherited_lock=None, request_extra=None):
    borrowed = inherited_lock is not None
    lock = inherited_lock if borrowed else (ROOT / 'transaction.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if not borrowed: lock.close()
        raise RuntimeError('另一个服务发布任务正在进行')
    extra = request_extra or {}
    if set(extra) - {'migration', 'selected'}:
        if not borrowed: lock.close()
        raise RuntimeError('Unsupported release request metadata')
    if (action == 'promote' and (set(extra) != {'selected'}
            or not re.fullmatch('[a-f0-9]{32}', str(extra.get('selected', ''))))
            or action != 'promote' and 'selected' in extra):
        if not borrowed: lock.close()
        raise RuntimeError('Promotion requires a fixed sealed candidate ID')
    try:
        recover_one(name, migration=extra.get('migration') if action == 'activate' and borrowed else None)
        migration_state = read(ROOT / name / 'migration-state.json')
        if migration_state.get('isolated') is False and action not in ('adopt', 'activate', 'check', 'check-import'):
            raise RuntimeError('服务已恢复为原启动方式，需先完成隔离迁移再发布')
        if action not in ('check', 'check-import', 'adopt') and (SERVICES / name / 'down').exists():
            raise RuntimeError('服务已停用，仅允许准备检查；发布流程不能顺带启动停用服务')
        require_idle(name)
        return _start_locked(action, name, lock, extra)
    finally:
        if not borrowed: lock.close()


def _start_locked(action, name, lock, extra):
    identity = uuid.uuid4().hex
    job = ROOT / 'jobs' / identity
    (job / 'tmp').mkdir(parents=True, mode=0o755)
    uid, gid = HOME.stat().st_uid, HOME.stat().st_gid
    os.chown(job, uid, gid)
    job.chmod(0o700)
    os.chown(job / 'tmp', uid, gid)
    request = {'service': name, 'id': identity, 'action': action, **extra}
    durable(job / 'request.json', request)
    task_state(name, id=identity, action=action, phase='QUEUED', running=True, ok=False, error='', version='', finishedAt='', startedAt=now(), message='后台发布任务已排队')
    with (ROOT / name / 'worker.private.log').open('ab') as log:
        subprocess.Popen([str(BASE / 'bin/python'), '-I', '-B', str(SCRIPT), 'worker', name, identity, str(lock.fileno())],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, pass_fds=(lock.fileno(),))
    return status(name)


def status(name):
    current, previous = manifest(name), manifest(name, 'previous')
    task = read(ROOT / name / 'task.json', {'phase': 'IDLE', 'running': False})
    pending = read(ROOT / name / 'pending.json')
    recovery_phase = pending.get('phase', '') in ('recovery-verifying', 'recovery-failed', 'recovery-ready')
    migration_recovery = bool(pending.get('migration')) and task.get('phase') == 'RECOVERING'
    if task.get('running') and not recovery_phase and not migration_recovery:
        probe = (ROOT / 'transaction.lock').open('a')
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            # A lock cannot survive power loss. Never keep displaying a lost worker.
            if (ROOT / name / 'pending.json').exists():
                task = task_state(name, phase='FAILED', ok=False, message='发布中断，等待启动恢复处理', error='恢复完成前禁止继续发布')
            else:
                task = task_state(name, phase='FAILED', ok=False, message='准备进程已退出，当前版本未切换', error='后台任务中断')
        finally:
            probe.close()
    migrated = read(ROOT / name / 'migration-state.json').get('isolated') is not False
    return {'service': name, 'managed': bool(current) and migrated, 'current': current, 'previous': previous, 'task': task}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['adopt', 'repack', 'activate', 'import', 'check-import', 'upgrade', 'check', 'promote', 'rollback', 'status', 'recover', 'prepare', 'worker', 'approve-state'])
    parser.add_argument('service', choices=sorted(SPECS))
    parser.add_argument('identity', nargs='?')
    parser.add_argument('fd', nargs='?', type=int)
    args = parser.parse_args()
    if args.action == 'prepare':
        if not args.identity or not re.fullmatch('[a-f0-9]{32}', args.identity):
            raise RuntimeError('Invalid preparation job')
        prepare(args.service, args.identity)
        return
    if os.geteuid() != 0:
        raise RuntimeError('Only the protected deployment controller can promote releases')
    os.umask(0o077)
    (ROOT / 'jobs').mkdir(exist_ok=True, mode=0o755)
    (ROOT / 'jobs').chmod(0o755)
    for name in SPECS:
        (ROOT / name).mkdir(exist_ok=True, mode=0o755)
        (ROOT / name).chmod(0o755)
        (ROOT / name / 'releases').mkdir(exist_ok=True, mode=0o755)
        (ROOT / name / 'releases').chmod(0o755)
    os.environ.update(PATH=str(BASE / 'bin') + ':/system/bin', PYTHONDONTWRITEBYTECODE='1')
    if args.action == 'worker':
        if args.fd is None or not args.identity:
            raise RuntimeError('Worker requires inherited transaction lock')
        # Ensure a manually invoked worker cannot bypass global serialization.
        os.fstat(args.fd)
        if os.readlink('/proc/self/fd/' + str(args.fd)) != str(ROOT / 'transaction.lock'):
            raise RuntimeError('Worker lock is not the protected transaction lock')
        worker(args.service, args.identity, args.fd)
        return
    if args.action in ('prepare', 'worker'):
        raise RuntimeError('Internal action')
    if args.action == 'status':
        result = status(args.service)
    elif args.action == 'approve-state':
        with (ROOT / 'transaction.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = install_report(ROOT, HOME, args.service, args.identity or '', durable)
    elif args.action == 'recover':
        result = {'recovered': recover_one(args.service)}
    elif args.action == 'promote':
        result = start('promote', args.service, request_extra={'selected': args.identity or ''})
    else:
        result = start(args.action, args.service)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error)[:500]}, ensure_ascii=False), flush=True)
        sys.exit(1)
