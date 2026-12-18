# SQLite SHA-3 extension

`shathree.c` is an unmodified copy of the official SQLite `ext/misc/shathree.c`.

- Upstream: <https://github.com/sqlite/sqlite/blob/master/ext/misc/shathree.c>
- Retrieved: 2026-12-19, via the connected GitHub file reader.
- Upstream Git blob SHA-1: `7cb0027e1227e08c7ede4e7c0a92708189826911`
- Exact source SHA-256: `96dedceafa129936a0501f15ea3ac051b1ff91f544f8457c1905e8f8aae6ca2e`
- License: public domain. The original author disclaims copyright in the file header; the original blessing remains intact. SQLite licensing: <https://sqlite.org/copyright.html>.

The fixed SHA-256 pins the actual bytes even if upstream `master` changes. Do not normalize this file's line endings or modify it silently. Source updates require review and an explicit allowlist change in both the build helper and validator.

`../../build-state-hash.py` builds with the existing Termux clang and headers into a unique private staging directory, checks the source hash, and runs only tiny owned fixtures. It installs no packages and changes no global library. It emits an attestation that binds source hash to binary hash and fixture results. Root installation remains a separate reviewed operation; copying an unreviewed attestation does not make it trustworthy.

The verifier accepts only root-protected `/data/local/router-releases/tools/state-hash/shathree.so`, plus a matching root-owned `attestation.json`. It has no extension-path flag, host fallback, or runtime download. The root verifier loads this tool into its own read-only SQLite connection, then immediately disables further extension loading. Service processes never load it.
