# CPA Usage Keeper Android build

- Upstream tag: `v2.2.2`
- Upstream commit: `b835dc560e3229ae7718e45231f6a900cbb30e15`
- Target: Android ARM64 (`android/arm64`, API 24+)
- Build: Go 1.26.11/CGO, Android NDK r27c (API 24), cross-compiled on Windows;
  official frontend embedded in the binary
- Binary: `build/cpa-usage-keeper-v2.2.2-android`
- Build manifest: `cpa-usage-keeper.build.json` beside the binary; stage it as
  `~/.stage/cpa-usage-keeper-v2.2.2-android.build.json`
- SHA-256: `f0d37e467de882040b9bdc6f863f20964fbe0b1a2af7be5fb1029c39d6ce15a8`
- Phone service: `~/router-stack/services/cpa-usage-keeper`
- Persistent data: `~/router-data/cpa-usage-keeper`
- Web address: `http://192.168.2.1:8320`

The installer verifies the checksum, version and CPA v8.0.12+ compatibility
before replacing files. Stage `backup-database.py` alongside the installer.
For upgrades, the installer preserves the existing environment and run scripts,
pauses healthd, CPA and the Keeper watchdog, stops Keeper, and creates a
standalone SQLite backup verified with `PRAGMA integrity_check` and SHA-256.
It waits for `/readyz` and the embedded HTML page before resuming services.
Migration can take several minutes; `/healthz` alone does not indicate readiness.
Failures restore both the old binary and the pre-upgrade database while retaining
the failed v2 database for diagnosis. Never open a migrated v2 database with v1.
The installed manifest is stored at `~/router-data/cpa-usage-keeper/build-info.json`.

Before staging the Android source archive, run `prepare-android-source.ps1`
against a clean checkout of the recorded upstream commit. It builds the Vite
frontend and packages the resulting `web/dist` with the Go source. The Android
build refuses archives without `web/dist/index.html`, and installation verifies
both `/healthz` and the embedded dashboard page.

Deployment on 2026-10-19 migrated all 616,503 existing usage events without
missing IDs; authenticated overview, pricing, CPA subscription and the embedded
JavaScript/CSS checks passed. CPA was upgraded to `v8.0.33-op7.1` first.
The pre-upgrade database is stored on the phone under
`~/router-data/cpa-usage-keeper/install-backups/20261019-152906/app.db`, with a
second verified copy in the workspace at
`backups/service-upgrade-20261019/keeper-v1/app.db`.

Deployment on 2026-10-27 updated v2.0.0 to v2.0.2 with the Vite dashboard
embedded. All 811,414 pre-upgrade usage-event IDs were retained; the snapshot
passed SQLite integrity checking. Authenticated overview, pricing, version,
readiness, and desktop/mobile dashboard checks passed. Frontend typechecking
and 1,571 tests passed, along with native token-processor and helper tests.
CPA was first updated to `v8.0.44-op7.1`. The verified pre-upgrade database is
at `~/router-data/cpa-usage-keeper/install-backups/20261027-122607/app.db`.

Deployment on 2026-11-09 updated v2.0.2 to v2.0.3 with the official Vite
dashboard embedded. Frontend typechecking and 1,569 tests passed, as did native
token-processor and helper tests. Authenticated session, version, overview,
API-key settings and readiness checks passed. Both served JavaScript and CSS
matched the newly built frontend byte for byte. SQLite integrity checking and
an ID comparison verified that all 963,238 pre-upgrade events were retained.
CPA was first updated to `v8.0.61-op7.1`. The verified pre-upgrade database is
at `~/router-data/cpa-usage-keeper/install-backups/20261109-193134/app.db`.

Deployment on 2026-11-11 updated v2.0.3 to v2.1.0 with the official dashboard
embedded, including the Models tab and live Request Events. Frontend
typechecking and 1,727 tests passed, along with native helper and quota tests.
The previous login session remained valid; version, readiness, overview,
API-key settings, model catalog and pricing checks passed. Served JavaScript
and CSS matched the build byte for byte. SQLite integrity checking and an ID
comparison verified that all 972,630 pre-upgrade events were retained.
CPA was first updated to `v8.0.67-op7.1`; its management page matches official
Management Center `v1.27.3`. The pre-upgrade database is at
`~/router-data/cpa-usage-keeper/install-backups/20261111-235030/app.db`.

Upstream v2.0 removed local/community ranking and persists request costs. It
rebuilds historical summaries from retained request details; changing current
pricing no longer changes historical costs automatically.

Deployment on 2026-11-18 updated v2.1.0 to v2.1.1 with the official dashboard
embedded. Frontend typechecking and 1,766 tests passed, along with native helper
and quota tests. The prior login remained valid; version, readiness, overview,
API-key settings, model catalog and pricing checks passed. Served JavaScript
and CSS matched the build byte for byte. SQLite integrity checking and an ID
comparison verified that all 992,420 pre-upgrade usage events were retained.
CPA was first updated to `v8.0.77-op7.1`; its official Management Center page is
`v1.28.1`. The verified database backup is at
`~/router-data/cpa-usage-keeper/install-backups/20261118-091103/app.db`.

Deployment on 2026-11-29 updated v2.1.1 to v2.1.2 with the official dashboard
embedded. Frontend typechecking and 1,972 tests passed, along with native helper,
token-processor and quota tests. The previous login session remained valid;
readiness, overview, API-key settings, model catalog and pricing checks passed.
Served JavaScript and CSS matched the build byte for byte. SQLite integrity
checking and an ID comparison retained all 1,058,046 pre-upgrade usage events.
CPA was first updated to `v8.1.8-op7.2` with its model-prefix patch preserved;
the official Management Center page is `v1.29.2`. The verified database backup
is at `~/router-data/cpa-usage-keeper/install-backups/20261129-003427/app.db`.

Deployment on 2026-12-02 updated v2.1.2 to v2.2.0. The overview-dimension and
quota-history-statistics migrations completed. SQLite integrity and ID checks
retained all 1,113,234 pre-upgrade events (1,056,571 active and 56,663 archived).
The existing environment, application settings, API-key settings and login
session were preserved. Authenticated readiness, version, overview, models
and pricing checks passed; served JavaScript/CSS match the build byte for byte.
Frontend typechecking, frontend tests, database migration tests and native
Android quota tests passed. Compilation ran on Windows, with only the quota
test executable run on the phone. The verified pre-upgrade database is at
`~/router-data/cpa-usage-keeper/install-backups/20261202-113937/app.db`.
The optional community ranking in v2.2 remains unenrolled.
CPA was subsequently upgraded to `v8.1.11-op7.2` and Management Center to
`v1.29.3`. Production Gemini, Claude and Codex streaming probes passed; Keeper
readiness, the existing session and authenticated APIs passed again, with new
usage events collected after the CPA restart.

Runtime tuning on 2026-12-02 sets `GOMAXPROCS=1` in the service entry point,
with an explicit environment override available. A 45-second CPU profile
identified quota-history row iteration and Go scheduling as the main steady
background cost. A read-only benchmark replayed the same 25,392-event cycle
at Go parallelism 8, 2 and 1 twice within one SQLite snapshot; all computed
results matched. In the warm pass, CPU time fell from 1.303 seconds at 8 to
0.217 seconds at 1, and elapsed time fell from 0.913 to 0.219 seconds. These
measurements describe that computation, not whole-device power savings.
Six concurrent authenticated overview requests passed after rollout, as did
the existing session, readiness, model and pricing endpoints. The released
binary, database schema, retained events and application configuration remain
unchanged. Temporary diagnostic profiling was removed after collection.
The installer preserves an existing service entry point; its default for a
new installation uses the tuned value.

Deployment on 2026-12-07 updated v2.2.0 to v2.2.1 with the official dashboard
embedded. Frontend typechecking and production build passed. The initial test
run passed 2,116 of 2,119 tests; two timing failures passed with a longer timeout
and reduced worker count. Restoring the exact upstream stylesheet bytes removed
a Windows CRLF-only assertion failure, and all seven tests in that suite passed.
Selected database/migration tests and the complete token-processor, helper and
quota suites passed natively on Android. Compilation ran on Windows.

The existing login session, environment, service entry point and `GOMAXPROCS=1`
tuning were preserved. Authenticated version, readiness, overview, API-key
settings, models and pricing checks passed; served JavaScript and CSS matched
the build byte for byte. SQLite integrity checking and an ID comparison across
active and archived usage events retained all 1,133,087 pre-upgrade events.
The verified database backup is at
`~/router-data/cpa-usage-keeper/install-backups/20261207-113348/app.db`.
CPA `v8.1.17-op7.3` completed a production Codex stream after both upgrades.

Deployment on 2026-12-13 updated v2.2.1 to v2.2.2, including the official
dashboard and its subscription tracking, quota value analysis and tiered cache
write pricing features. Frontend typechecking, production build and all 2,394
tests passed. Android-native checks passed for database opening/insertion,
cache and subscription storage, the migration suite, token processing, helpers,
pricing, quotas and the affected API endpoints. Cross-compiled test executables
ran with their upstream source fixtures in a separate staging directory.

The previous login, environment, service scripts and `GOMAXPROCS=1` tuning were
preserved. Authenticated status, overview, model and pricing endpoints passed;
served JavaScript/CSS matched the build byte for byte. SQLite integrity checking
and an ID comparison across active/archived events retained all 1,158,417
pre-upgrade records. The verified database backup is at
`~/router-data/cpa-usage-keeper/install-backups/20261213-212751/app.db`.
CPA `v8.1.23-op7.3` completed a GPT-6.3 Astra Responses stream after both upgrades.
