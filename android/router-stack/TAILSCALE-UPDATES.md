# Tailscale Root updater

The service list and Tailscale page provide one-click stable upgrades and manual
rollback. Automatic installation is optional and disabled by default. It uses
the dashboard's hourly checker, with no additional persistent daemon.

## Install

Keep the existing Root installation at `/data/adb/tailscale`. Stage these files
under Termux `~/.stage/tailscale-updater/` with LF line endings:

- `tailscale-control.sh`
- `tailscale-upgrade.py`
- `tailscale-upgrade-recover.sh`
- `25-tailscale-root.sh`
- `install-tailscale-updater.sh`

Generate `SHA256SUMS` for the first four files, record its digest independently,
then run as Root:

```sh
sh /data/data/com.termux/files/home/.stage/tailscale-updater/install-tailscale-updater.sh <SHA256SUMS-digest>
```

The installer verifies checksums and syntax, backs up existing helpers, replaces
them atomically and adopts the existing daemon with the updated supervisor. It
checks that the daemon PID did not change. Installation failure restores the
previous helpers. Deploy the matching Router Admin backend/frontend afterward.

## Behavior

- Download the stable ARM64 tarball and SHA256 from `pkgs.tailscale.com` over
  HTTPS. Require matching CLI/daemon versions and ARM64 ELF headers before any
  service interruption. An up-to-date installation is never restarted.
- Hold a kernel file lock through the detached worker. Concurrent upgrades and
  conflicting start/stop/login actions are blocked. HTTP disconnects and reloads
  do not cancel the task; the next page attaches to persistent `status.json`.
- Back up both executables, stop the daemon and copy its state consistently.
  Retain the last two updater-created backups. Existing legacy backups remain.
- Verify the real running executable, both versions, node identity, IPs, online
  state, relevant preferences and previously approved subnet routes. Failure
  restores the old executable pair and the matching state, then verifies them.
- A durable journal precedes installation. After a crash or reboot, the native
  supervisor repairs an incomplete install before starting the daemon. Recovery
  uses Android system tools only. A committed successful install is finalized,
  rather than downgraded. Recovery can be retried after another interruption.
- Automatic installs run only in the configured Beijing-time maintenance hour
  (default 04:00), after the GitHub stable release is at least 24 hours old.
  Tailnet management connections, queued TCP data and active Tail traffic defer
  work. Recheck maintenance settings and traffic after downloading. A failed
  target is quarantined from automatic retry; a manual attempt is still allowed.

The device must already be online for upgrades or rollback. Current startup
arguments, underlay handling and CPU affinity remain in the existing supervisor.
Manual rollback restores the selected version's login and route state too; the
UI asks for confirmation. Tailnet connections can briefly disconnect during the
binary switch. A failed underlying network or disk can still require local
administration; automatic recovery cannot guarantee reachability in every case.

## Private runtime data

`/data/adb/tailscale/updates/` and `backups/` are Root-only. Task status, policy,
locks, journals, state snapshots and logs stay there. The public API exposes a
typed task summary and policy, never state snapshots, keys or raw account data.
Do not commit runtime directories or backup archives.

For diagnostics run the Root-owned Python helper with `status`. `verify` checks
the official candidate archive without restarting production. `start`,
`rollback`, `settings` and `auto` are fixed actions; there is no caller-supplied
download URL, program path or shell command. `worker` is internal.

Run `python test_tailscale_upgrade.py` from a staging copy on Termux. Tests use
temporary sandbox paths, including native recovery and lock behavior; they do
not operate on the installed service.
