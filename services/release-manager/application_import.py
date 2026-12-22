"""Verify fixed application imports before copying assets into a private release."""
import hashlib
from pathlib import Path, PurePosixPath
import tarfile


def extract_application(archive, destination, expected):
    archive, destination = Path(archive), Path(destination)
    if archive.is_symlink() or not archive.is_file():
        raise RuntimeError('Application import must be a regular archive')
    # Hash and extract the same open file, avoiding an intake replacement race.
    with archive.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
            raise RuntimeError('Application archive checksum mismatch')
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode='r:*') as source:
            members = source.getmembers()
            seen, size = set(), 0
            if len(members) > 30000:
                raise RuntimeError('Application archive exceeds file budget')
            for member in members:
                name = PurePosixPath(member.name)
                key = str(name)
                if (not member.name or name.is_absolute() or '..' in name.parts or '\\' in member.name
                        or key in seen or not (member.isfile() or member.isdir())):
                    raise RuntimeError('Unsafe application archive member')
                seen.add(key)
                size += member.size
                if size > 512 * 1024**2:
                    raise RuntimeError('Application archive exceeds size budget')
            destination.mkdir(mode=0o700)
            for member in members:
                path = destination / member.name
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True, mode=0o700)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with source.extractfile(member) as incoming, path.open('xb') as output:
                        for block in iter(lambda: incoming.read(1024 * 1024), b''):
                            output.write(block)
                    path.chmod(0o755 if member.mode & 0o111 else 0o644)
    return destination
