"""Build a source-only release; never package runtime data or credentials."""
import argparse
import hashlib
import json
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    root = args.workspace.resolve(strict=True)
    output = args.output.resolve()
    if output.is_relative_to(root):
        raise SystemExit("Release output must be outside the workspace")
    output.mkdir(parents=True, exist_ok=True)
    for name in ("apps/ui-host/index.html", "tools/ui-builder/node_modules/esbuild/lib/main.js", "tools/ui-builder/node_modules/npm/bin/npm-cli.js"):
        if not (root / name).is_file():
            raise SystemExit("Install the trusted UI compiler before packaging")
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    skipped = {"tests", "finance_tests", "__pycache__", "node_modules", ".git", ".pytest_cache", ".ruff_cache"}
    paths = []
    for relative in ("apps/api", "apps/ui-host", "policy-packs"):
        for path in (root / relative).rglob("*"):
            if (path.is_file() and not path.is_symlink() and not skipped.intersection(path.relative_to(root).parts)
                    and path.suffix not in {".pyc", ".db", ".sqlite", ".log"} and path.name != ".env"):
                paths.append(path)
    # Only this trusted, integrity-locked build toolkit is shipped. Product UI
    # dependencies and compiled bundles stay in persistent application caches.
    toolkit = root / 'tools/ui-builder'
    for path in toolkit.rglob('*'):
        parts = path.relative_to(toolkit).parts
        if path.is_file() and not path.is_symlink() and not {'tests', 'test', '.git', '__pycache__'}.intersection(parts) and path.suffix not in {'.pyc', '.log'}:
            paths.append(path)
    manifest = {"release_id": stamp + "-" + head[:8], "base_commit": head, "built_at": stamp,
                "working_tree": bool(subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"], text=True)),
                "source": {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}}
    (output / "release.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
    with tarfile.open(output / "release.tar.gz", "w:gz") as archive:
        for path in sorted(paths):
            def executable_compiler(info):
                if info.name.endswith('/@esbuild/linux-arm64/bin/esbuild'):
                    info.mode = 0o755
                return info
            archive.add(path, arcname=path.relative_to(root).as_posix(), recursive=False, filter=executable_compiler)
        archive.add(output / "release.json", arcname="release.json", recursive=False)
    lock = root / "deploy/termux/runtime-requirements.lock.txt"
    update = {"spec": "studioos.release/v1", "release_id": manifest["release_id"], "built_at": stamp,
              "archive_sha256": hashlib.sha256((output / "release.tar.gz").read_bytes()).hexdigest(),
              "manifest_sha256": hashlib.sha256((output / "release.json").read_bytes()).hexdigest(),
              "runtime_lock_sha256": hashlib.sha256(lock.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
              "schema_policy": "additive"}
    (output / "update.json").write_text(json.dumps(update, indent=2), encoding="utf-8", newline="\n")
    print(json.dumps({"release_id": manifest["release_id"], "source_files": len(paths), "output": str(output)}))


if __name__ == "__main__":
    main()
