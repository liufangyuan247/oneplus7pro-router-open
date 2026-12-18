"""Bind a successful isolated state round trip to exact executable/runtime hashes."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

ID = re.compile(r'^[a-f0-9]{32}$')
SHA = re.compile(r'^[a-f0-9]{64}$')
STATEFUL = {'openlist', 'qbittorrent', 'cpa', 'cpa-usage-keeper', 'aria2',
            'adguardhome', 'samba', 'router-admin', 'pairdrop', 'searxng'}


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def runtime_files(manifest):
    return {name: value for name, value in manifest['files'].items() if name != manifest['binary']}


def needs_report(name, source, candidate):
    if name not in STATEFUL:
        return False
    if source['version'] == candidate['version'] and source['files'] == candidate['files']:
        return False
    # Adding an alias for an already snapshotted identical library changes no
    # code or data format. Never treat replacing a library as an alias repair.
    old, new = source['files'], candidate['files']
    if source['version'] == candidate['version'] and all(new.get(k) == v for k, v in old.items()):
        library_hashes = {v for k, v in old.items() if k.startswith('lib/')}
        added = {k: v for k, v in new.items() if k not in old}
        if added and all(k.startswith('lib/') and v in library_hashes for k, v in added.items()):
            return False
    return True


def protected_json(path, *, owner=0):
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
        raise RuntimeError('State compatibility evidence must be a protected regular file')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_ino != info.st_ino or opened.st_dev != info.st_dev or opened.st_size > 16 * 1024**2:
            raise RuntimeError('State evidence changed or exceeds its size budget')
        return json.load(stream)


def validate_report(report, service):
    if (report.get('kind') != 'isolated-state-roundtrip' or report.get('service') != service
            or report.get('status') != 'PASSED_STATE_ROUNDTRIP' or report.get('compatible') is not True
            or report.get('isolationVerified') is not True):
        raise RuntimeError('Data compatibility requires a successful isolated round trip')
    isolation = report.get('isolation', {})
    if (not all(isolation.get(key) is True for key in ('privateMounts', 'privateNetwork', 'privateRootfs'))
            or isolation.get('candidateRunsAsRoot') is not False or isolation.get('hostProcfsExposed') is not False):
        raise RuntimeError('State validation isolation was not established')
    sequence = report.get('sequence', [])
    if [step.get('artifact') for step in sequence] != ['source', 'candidate', 'source']:
        raise RuntimeError('State report lacks forward and backward opening')
    if not all(step.get('ready') is True and step.get('openedPrivateState') is True
               and step.get('changedProtectedObjects') == [] for step in sequence):
        raise RuntimeError('State report did not preserve protected data')
    for key in ('source', 'candidate'):
        artifact = report.get(key, {})
        files = artifact.get('runtimeFiles')
        if (not SHA.fullmatch(str(artifact.get('sha256', ''))) or not artifact.get('version')
                or not isinstance(files, dict) or not files
                or artifact.get('runtimeSha256') != canonical_hash(files)):
            raise RuntimeError('State report lacks exact executable and runtime fingerprints')
    return report


def artifact_matches(artifact, manifest):
    return (artifact.get('version') == manifest['version']
            and artifact.get('sha256') == manifest['files'][manifest['binary']]
            and artifact.get('runtimeFiles') == runtime_files(manifest))


def require_approval(root, service, source, candidate, *, owner=0):
    if not needs_report(service, source, candidate):
        return
    policy = Path(root) / service / 'state-compatibility.json'
    try:
        registry = protected_json(policy, owner=owner)
        for entry in registry.get('validatedPairs', []):
            checksum = entry.get('reportSha256', '')
            if not SHA.fullmatch(str(checksum)):
                continue
            path = policy.parent / 'compatibility-reports' / (checksum + '.json')
            report = validate_report(protected_json(path, owner=owner), service)
            if canonical_hash(report) != checksum:
                continue
            first, second = report['source'], report['candidate']
            if ((artifact_matches(first, source) and artifact_matches(second, candidate))
                    or (artifact_matches(second, source) and artifact_matches(first, candidate))):
                return
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        pass
    raise RuntimeError('数据格式兼容性尚未由该程序和依赖的实际往返验证批准，已保留当前版本')


def install_report(root, home, service, identity, durable):
    if os.geteuid() != 0 or service not in STATEFUL or not ID.fullmatch(identity):
        raise RuntimeError('Fixed service and private validation report ID required')
    source = Path(home) / '.stage/state-compatibility' / identity / 'report.private.json'
    if source.parent.is_symlink() or source.parent.parent.is_symlink():
        raise RuntimeError('State report workspace may not be a symbolic link')
    report = validate_report(protected_json(source), service)
    checksum = canonical_hash(report)
    folder = Path(root) / service / 'compatibility-reports'
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    report_file = folder / (checksum + '.json')
    durable(report_file, report)
    report_file.chmod(0o600)
    policy = folder.parent / 'state-compatibility.json'
    registry = protected_json(policy) if policy.exists() else {'schemaVersion': 2, 'compatiblePairs': [], 'validatedPairs': []}
    registry['schemaVersion'] = 2
    entries = registry.setdefault('validatedPairs', [])
    if not any(item.get('reportSha256') == checksum for item in entries):
        entries.append({'reportSha256': checksum})
    pair = [report['source']['version'], report['candidate']['version']]
    pairs = registry.setdefault('compatiblePairs', [])
    if not any(set(existing) == set(pair) for existing in pairs):
        pairs.append(pair)
    durable(policy, registry)
    return {'service': service, 'reportSha256': checksum, 'versions': pair, 'approved': True}
