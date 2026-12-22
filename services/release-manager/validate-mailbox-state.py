"""PairDrop mailbox state round trip without creating a network namespace.

The exact private Node runtime opens a private state copy through the shipped
mailbox module. A trusted harness supplies one private Unix listener; seccomp
denies IP sockets, bind, connect and datagram sends. No production API is called.
"""
import argparse
import ctypes
import errno
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import time
import uuid

ROOT = Path('/data/local/router-releases')
HOME = Path('/data/data/com.termux/files/home')


def network_filter():
    # AArch64 seccomp_data: nr at 0, arch at 4, args[0] at 16.
    code = [[0x20, 0, 0, 4], [0x15, 1, 0, 0xc00000b7], [0x06, 0, 0, 0x50000 | errno.EPERM],
            [0x20, 0, 0, 0]]
    denied = (200, 203, 206, 211, 269, 97, 268, 280, 425, 426, 427)
    for number in denied:
        code += [[0x15, 0, 1, number], [0x06, 0, 0, 0x50000 | errno.EPERM]]
    code += [[0x15, 1, 0, 198], [0x15, 0, 3, 199], [0x20, 0, 0, 16],
             [0x15, 1, 0, 1], [0x06, 0, 0, 0x50000 | errno.EPERM],
             [0x06, 0, 0, 0x7fff0000]]
    return code


def load_common():
    path = ROOT / 'controller-current/manager/validate-state-compatibility.py'
    spec = importlib.util.spec_from_file_location('isolated_state_common', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def checksum(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def canonical(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


HARNESS = '''import http from 'node:http';
import express from '/runtime/app/node_modules/express/index.js';
import {mountMailbox} from '/runtime/app/server/router-mailbox.js';
const app=express();
mountMailbox(app,{dataDir:'/state/mailbox',clock:{now:()=>Number(process.env.FIXTURE_NOW)}});
http.createServer(app).listen({fd:Number(process.env.FIXTURE_LISTENER)});
'''


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost', timeout=3)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class PrivateMailbox:
    def __init__(self, common, rootfs, artifact, work, label, uid, clock):
        self.common, self.rootfs, self.artifact = common, rootfs, artifact
        self.work, self.label, self.uid, self.clock = work, label, uid, clock
        self.socket = work / 'http.sock'
        self.proof = rootfs / 'fixture/network-proof.json'
        self.process = None

    def before_exec(self):
        m = self.common
        Path('/proc/self/oom_score_adj').write_text('500')
        m._syscall('unshare', m.CLONE_NEWNS)  # Mounts only; never CLONE_NEWNET.
        m._mount(None, '/', flags=m.MS_REC | m.MS_PRIVATE)
        for name in ('system', 'apex', 'vendor'):
            m._bind_readonly('/' + name, self.rootfs / name)
        for name in ('null', 'zero', 'random', 'urandom'):
            m._bind_readonly('/dev/' + name, self.rootfs / 'dev' / name)
        m._bind_readonly('/proc/self', self.rootfs / 'proc/self')
        m._bind_readonly(self.artifact, self.rootfs / 'runtime')
        os.chroot(self.rootfs)
        os.chdir('/')
        m._drop_privileges(self.uid)
        values = network_filter()
        instructions = (m.SockFilter * len(values))(*(m.SockFilter(*row) for row in values))
        program = m.SockProgram(len(values), instructions)
        m._syscall('prctl', 22, 2, ctypes.byref(program), 0, 0)
        denied = []
        for domain in (socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK, socket.AF_PACKET):
            try:
                socket.socket(domain, socket.SOCK_STREAM).close()
            except PermissionError:
                denied.append(int(domain))
        assert len(denied) == 4
        with socket.socket(socket.AF_UNIX) as probe:
            for method in (probe.bind, probe.connect):
                try:
                    method('/state/forbidden.sock')
                except PermissionError:
                    continue
                raise RuntimeError('Network filter failed closed-boundary probe')
        os.write(self.proof_fd, json.dumps({'ipDomainsDenied': denied, 'bindDenied': True, 'connectDenied': True}).encode())
        os.fsync(self.proof_fd)
        os.close(self.proof_fd)

    def start(self):
        self.socket.unlink(missing_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.socket))
        self.listener.listen(16)
        self.proof.unlink(missing_ok=True)
        self.proof_fd = os.open(self.proof, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o400)
        env = {'HOME': '/home', 'TMPDIR': '/tmp', 'PATH': '/system/bin', 'LD_LIBRARY_PATH': '/runtime/lib',
               'FIXTURE_NOW': str(self.clock), 'FIXTURE_LISTENER': str(self.listener.fileno())}
        try:
            with (self.work / (self.label + '.private.log')).open('wb') as log:
                self.process = subprocess.Popen(['/runtime/bin/node', '/fixture/mailbox-state.mjs'], env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True,
                    pass_fds=(self.listener.fileno(), self.proof_fd), preexec_fn=self.before_exec, start_new_session=True)
        finally:
            os.close(self.proof_fd)
            self.listener.close()
        for _ in range(80):
            if self.process.poll() is not None:
                raise RuntimeError('Private mailbox exited; inspect private fixture log')
            try:
                status, _ = self.request('/devices/me')
                if status == 401:
                    return self
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(.1)
        raise RuntimeError('Private mailbox readiness timed out')

    def request(self, path, *, method='GET', identity=None, body=None, cookie=None):
        headers = {'Host': 'localhost', 'Connection': 'close'}
        if identity:
            headers['Authorization'] = 'Bearer ' + identity['device']['id'] + ':' + identity['token']
        if cookie:
            headers['Cookie'] = cookie
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        elif isinstance(body, bytes):
            headers['Content-Type'] = 'application/octet-stream'
        client = UnixHTTP(self.socket)
        try:
            client.request(method, '/mailbox/api' + path, body=body, headers=headers)
            response = client.getresponse()
            data = response.read(2 * 1024**2)
            return response.status, data
        finally:
            client.close()

    def evidence(self):
        pid = self.process.pid
        fields = dict(line.split(':', 1) for line in Path(f'/proc/{pid}/status').read_text().splitlines() if ':' in line)
        assert set(fields['Uid'].split()) == {str(self.uid)}
        assert fields['NoNewPrivs'].strip() == '1' and fields['Seccomp'].strip() == '2'
        assert all(int(fields[key].strip(), 16) == 0 for key in ['CapEff', 'CapPrm', 'CapBnd'])
        assert os.path.samefile(f'/proc/{pid}/root', self.rootfs)
        assert os.path.samefile(f'/proc/{pid}/root/proc/self/root', self.rootfs)
        assert os.path.samefile(f'/proc/{pid}/exe', self.artifact / 'bin/node')
        assert os.stat(f'/proc/{pid}/ns/mnt').st_ino != os.stat('/proc/self/ns/mnt').st_ino
        assert os.stat(f'/proc/{pid}/ns/net').st_ino == os.stat('/proc/self/ns/net').st_ino
        assert '/data/data/com.termux/files/usr/lib/' not in Path(f'/proc/{pid}/maps').read_text()
        proof = json.loads(self.proof.read_text())
        assert len(proof['ipDomainsDenied']) == 4 and proof['bindDenied'] and proof['connectDenied']
        assert int(fields['VmRSS'].split()[0]) < 384 * 1024
        return {'networkIsolationMode': 'inherited-private-unix-listener-and-seccomp', 'networkProbe': proof,
                'privateMounts': True, 'privateNetwork': True, 'privateRootfs': True,
                'candidateRunsAsRoot': False, 'hostProcfsExposed': False}

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)


def validate(candidate_id):
    if not re.fullmatch('[a-f0-9]{32}', candidate_id) or os.geteuid() != 0 or os.uname().machine != 'aarch64':
        raise RuntimeError('Fixed candidate ID and Android ARM64 root required')
    os.umask(0o077)
    os.nice(15)
    os.sched_setaffinity(0, {0, 1, 2, 3})
    common = load_common()
    identity = uuid.uuid4().hex
    work = Path('/data/local/tmp') / ('op7mb-' + identity)
    work.mkdir(mode=0o700)
    rootfs = work / 'rootfs'
    uid = HOME.stat().st_uid
    common.make_rootfs(rootfs, uid)
    for name in ('runtime', 'fixture', 'proc/self'):
        (rootfs / name).mkdir(parents=True, exist_ok=True, mode=0o755)
        (rootfs / name).chmod(0o755)
    (rootfs / 'fixture/mailbox-state.mjs').write_text(HARNESS)
    (rootfs / 'fixture/mailbox-state.mjs').chmod(0o444)
    source = (ROOT / 'pairdrop/current').resolve()
    candidate = ROOT / 'pairdrop/releases' / candidate_id
    artifacts = {}
    for label, slot in [('source', source), ('candidate', candidate)]:
        manifest = json.loads((slot / 'manifest.json').read_text())
        assert manifest['service'] == 'pairdrop' and manifest['id'] == slot.name
        for relative, expected in manifest['files'].items():
            path = slot / relative
            assert Path(relative).is_relative_to('.') and '..' not in Path(relative).parts
            assert not path.is_symlink() and checksum(path) == expected
        runtime = {k: v for k, v in manifest['files'].items() if k != manifest['binary']}
        artifacts[label] = {'version': manifest['version'], 'sha256': manifest['files'][manifest['binary']],
                            'runtimeFiles': runtime, 'runtimeSha256': canonical(runtime)}
    live = HOME / 'router-data/pairdrop/mailbox'
    for path in live.rglob('*'):
        if path.is_symlink() or (not path.is_dir() and not path.is_file()):
            raise RuntimeError('Mailbox has a nonregular member or an in-progress operation')
    if sum(p.stat().st_size for p in live.rglob('*') if p.is_file()) > 128 * 1024**2:
        raise RuntimeError('Private snapshot exceeds 128 MiB; finish pending deliveries first')
    if any((live / 'blobs').glob('*.part')):
        raise RuntimeError('Upload is active; private snapshot was not taken')
    mailbox = rootfs / 'state/mailbox'
    shutil.copytree(live, mailbox)
    common.private_chown(mailbox, uid)
    protected_files = {p.relative_to(mailbox).as_posix(): checksum(p) for p in mailbox.rglob('*') if p.is_file() and p.name != 'devices.json'}
    protected_devices = {d['id']: d for d in json.loads((mailbox / 'devices.json').read_text())}
    metas = [json.loads(p.read_text()) for p in (mailbox / 'meta').glob('*.json')]
    clock = min([int(time.time() * 1000)] + [int(x['createdAt']) + 1 for x in metas])
    sequence, identities, payloads = [], [], []
    for index, (label, slot) in enumerate([('source', source), ('candidate', candidate), ('source', source)]):
        process = PrivateMailbox(common, rootfs, slot, work, str(index), uid, clock)
        try:
            process.start()
            isolation = process.evidence()
            if index == 0:
                for name in ('Forward fixture', 'Backward fixture'):
                    code, raw = process.request('/devices', method='POST', body={'name': name})
                    assert code == 201
                    identities.append(json.loads(raw))
            code, raw = process.request('/devices', identity=identities[0])
            assert code == 200
            roster = {d['id']: d for d in json.loads(raw)['devices']}
            assert all(key in roster and roster[key]['name'] == value['name'] for key, value in protected_devices.items())
            for recipient, record, body in payloads:
                code, raw = process.request('/files/' + record['id'] + '/content', identity=recipient)
                assert code == 200 and raw == body
            if index < 2:
                sender, recipient = identities[index], identities[1-index]
                text = 'State round trip 中文 ' + str(index)
                code, raw = process.request('/messages', method='POST', identity=sender,
                    body={'to': recipient['device']['id'], 'text': text})
                assert code == 201
                record = json.loads(raw)['file']
                payloads.append((recipient, record, text.encode()))
                binary = bytes(range(256)) * 4
                code, raw = process.request('/files?to=' + recipient['device']['id'] +
                    '&name=state-fixture.bin&size=' + str(len(binary)), method='POST', identity=sender, body=binary)
                assert code == 201
                payloads.append((recipient, json.loads(raw)['file'], binary))
            if index == 1:
                from urllib.parse import quote
                cookie = 'mailbox_auth=' + quote(identities[0]['device']['id'] + ':' + identities[0]['token'], safe='')
                code, raw = process.request('/devices/session', method='POST', cookie=cookie)
                assert code == 200 and json.loads(raw)['device']['id'] == identities[0]['device']['id']
        finally:
            process.stop()
        current = {d['id']: d for d in json.loads((mailbox / 'devices.json').read_text())}
        assert all(current.get(key) == value for key, value in protected_devices.items())
        assert all(checksum(mailbox / name) == value for name, value in protected_files.items())
        sequence.append({'artifact': label, 'ready': True, 'openedPrivateState': True, 'changedProtectedObjects': []})
    report = {'schemaVersion': 1, 'kind': 'isolated-state-roundtrip', 'service': 'pairdrop',
              'status': 'PASSED_STATE_ROUNDTRIP', 'compatible': True, 'isolationVerified': True,
              'isolation': isolation, 'source': artifacts['source'], 'candidate': artifacts['candidate'],
              'sequence': sequence, 'validationScope': 'exact-runtime mailbox module and copied mailbox state',
              'networkNamespacesCreated': False, 'protectedDevices': len(protected_devices), 'protectedFiles': len(protected_files)}
    output = HOME / '.stage/state-compatibility' / identity
    output.mkdir(parents=True, mode=0o700)
    (output / 'report.private.json').write_text(json.dumps(report, indent=2))
    # The report retains fingerprints; private state copies are no longer needed.
    assert work.parent == Path('/data/local/tmp') and work.name == 'op7mb-' + identity
    shutil.rmtree(work)
    return {'passed': True, 'reportId': identity, 'networkNamespacesCreated': False, 'sequence': sequence}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate_id')
    args = parser.parse_args()
    print(json.dumps(validate(args.candidate_id)))
