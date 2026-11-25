# Automatic Gemini and Claude model mapping

## Request-time matching

The Android build applies `patches/0001-antigravity-longest-model-prefix.patch`
to CPA's shared request resolver. New compatibility names work on their first
request, without polling logs, adding another proxy or writing aliases per
request. The rules reuse CPA's existing OAuth model-alias configuration and
live model registry.

Resolution order is:

1. CPA's explicit plugin/provider routes and Home routing retain their behavior.
2. Exact registered model IDs and configured aliases use normal CPA routing.
3. Otherwise, try configured terminal-`*` aliases, longest fixed prefix first.
4. If no rule matches, try registered model/alias prefixes, longest first,
   removing complete `-` suffix components.
5. Without a match, return CPA's existing `model_not_found` error.

For example, configure this entry in the existing Antigravity model-alias
editor (or the equivalent v8 YAML):

```yaml
oauth:
  model-alias:
    antigravity:
      - name: gemini-3.1-flash-lite
        alias: gemini-3.1-flash-lite-*
        fork: true
```

Keep existing entries when adding a rule. `name` is the literal upstream target;
`alias` is the client pattern. Only one terminal `*` is supported; it matches any
remaining suffix, including an empty suffix. Interior `*`, `?`, capture groups
and target substitution are not supported. Use `-*` to keep a token boundary;
a broader pattern such as `gemini-3.1-flash*` deliberately matches more names.
If both `gemini-3.1-flash-*` and `gemini-3.1-flash-lite-*` match, the latter wins.
An explicit broad rule also wins over a longer automatically inferred prefix.
The alias is registered only when its upstream model is available to the
account, following CPA's existing alias registration behavior.

With no wildcard rule, `gemini-3.1-flash-lite-preview` still resolves to
`gemini-3.1-flash-lite`, ahead of a registered `gemini-3.1-flash`.
`claude-sonnet-5.5-preview` can resolve to the existing `claude-sonnet-5.5`
alias, which retains its configured `claude-sonnet-5-5-high` target.
The automatic fallback uses literal prefixes rather than a common substring:
`gemini-3.10-flash` cannot match `gemini-3.1-flash`, and unknown versions are
not changed to the nearest version. The fallback does not modify configuration.
An operator can intentionally override it with an explicit wildcard rule.

Reasoning suffixes such as `(high)` survive mapping. The original requested
name remains in execution metadata; resolution continues through normal
credential selection, OAuth aliases, cooldowns and upstream execution. Alias
options retain CPA's behavior. With `force-mapping`, responses use the concrete
client-requested name rather than the wildcard pattern. Wildcard alias IDs are
visible in the official catalog/editor; they are routing patterns.

Matching applies to otherwise unknown `gemini-` and `claude-` names and selects
only the Antigravity provider. Exact routes to other providers remain intact.
Names containing characters other than ASCII letters, digits, `-` and `.`
(after CPA parses its reasoning suffix) are not inferred. Scoped names such as
`tenant/gemini-...` and unrelated model families keep CPA's behavior.

Registrations are consulted on every request, including during cooldown, so
capacity changes cannot silently select a shorter/different model. A newly
registered exact name wins immediately. This is a naming heuristic: an added
suffix does not grant a new capability or enable an unavailable upstream model.

The private Android builder applies the public patch with `git apply --check`,
runs resolver, alias, execution and registry tests, and records the patch SHA256
in its manifest. A conflicting upstream upgrade stops before publishing an
artifact, requiring review instead of silently dropping the behavior. This is
a small local source patch; the official management page stays unchanged.

Tests cover exact/wildcard/fallback precedence, longest-prefix selection, Claude
aliases, token/version boundaries, malformed names, live registrations, cooldown
stability, request metadata, response rewriting, and normal/stream/count execution.
Run in the patched upstream checkout:

```sh
go test ./sdk/api/handlers ./sdk/cliproxy/auth -run 'Test(AntigravityLongestPrefix|ConcreteWildcardResponseAlias)' -count=1
```

## Batch maintenance of short aliases

`sync-model-aliases.py` reads the local CPA `/v1/models` catalog and adds all
unambiguous Antigravity Gemini and Claude aliases in one management API PATCH.
It uses the existing client and management key files on the phone; callers do
not supply credentials or upstream URLs. This separate batch helper uses only
the official management API.

For example, `gemini-4-neon-xhigh` gains the additional client name
`gemini-4-neon`, and `gemini-3.8-flash-high` gains `gemini-3.8-flash`. Every
generated entry uses `fork: true`, keeping the original model ID available.
Response-model rewriting is not enabled.

On a build supporting the patch above, set `wildcardAliases: true` in the
existing sync policy. In this mode the same model gains the configured rule
`gemini-4-neon*` instead of an exact `gemini-4-neon` alias. The rule covers the
bare name and suffixed variants. Each batch also removes exact aliases when
their effective longest wildcard rule has the same target and all the same
options (`fork`, `force-mapping`, display name and any other stored fields).
Different targets/options remain explicit exceptions. Existing wildcard rules
are never retargeted. Repeated runs keep the configuration compact and do not
recreate equivalent exact aliases. Cleanup-only batches are backed up and use
the same conflict checks and rollback as additions. Enable this policy only
after deploying the compatible binary; it defaults to off for old builds.

For Claude, `claude-sonnet-5-5-high` gains `claude-sonnet-5-5` and the same-version
spelling `claude-sonnet-5.5`; Opus and Haiku follow the same version rule. Both
spellings are checked for native-name and manual-alias conflicts independently.
Claude credentials outside Antigravity are not changed. Unversioned names such
as `claude-sonnet` are not generated as implicit latest-model selectors.

Only terminal `-xhigh`, `-high`, `-medium`, and `-low` variants are considered.
An existing real model keeps its name. Existing manual aliases, their options,
and other providers are preserved, apart from the equivalent-exact cleanup
explicitly enabled above. If multiple variants would produce the same
alias, the helper reports the candidates and skips it. Existing alias targets
are never automatically changed, including during quota cooldowns.
The batch helper does not generate preview/stable names, different versions,
product codenames, image variants or `latest` aliases. Request-time wildcard and prefix
matching above is independent of this helper. A model absent from the
account's registered catalog cannot be enabled by inventing an alias.

## Install on the existing phone

Stage `sync-model-aliases.py`, `model-alias-sync-hook.sh`, and
`install-model-alias-sync.py` under Termux `~/.stage/cpa-model-aliases/` with LF
line endings. Independently record SHA256 for the first two files, then run:

```sh
python ~/.stage/cpa-model-aliases/install-model-alias-sync.py <helper-sha256> <hook-sha256>
```

The installer verifies hashes and shell/Python syntax, backs up the previous
helper, policy and health monitor, applies the initial batch, and restarts only
`healthd` to attach the scheduling hook. CPA and other services stay running.
For fresh router installs, `install-termux.sh` also sources the hook when it is
present. The existing health monitor starts the short-lived helper at most once
every five minutes; the helper itself contacts CPA only when due. No additional
resident daemon is installed.

The initial policy enables a local catalog check every 15 minutes. CPA still
controls its upstream catalog/entitlement refresh cadence (currently three
hours). New matching models gain aliases on a subsequent local check. Scheduled
failures back off for five minutes and retain the last working configuration.
Every changing batch saves the previous provider mapping, checks for concurrent
edits, confirms model-list registration, and checks that the rest of CPA's
configuration is unchanged. Failed confirmation restores the previous provider
mapping only when nobody has edited it afterward. Ambiguous network failures
are reconciled by reading CPA before retrying a write.

## Use

```sh
# Preview all proposed aliases without changing CPA.
python "$PREFIX/bin/cpa-model-alias-sync"

# Apply the entire batch once; safe to repeat.
python "$PREFIX/bin/cpa-model-alias-sync" --apply

# Read policy, last outcome, skipped candidates and next scheduled check.
python "$PREFIX/bin/cpa-model-alias-sync" --status
```

Private runtime files under `~/router-data/cpa/`:

- `model-alias-sync-policy.json`: `{"enabled":true,"intervalSeconds":900}`.
  Add `"wildcardAliases":true` for wildcard generation and equivalent-exact
  cleanup on compatible builds.
  Set `enabled` to `false` to stop future automatic batches; aliases already
  added remain usable. Accepted check intervals are 300–86400 seconds.
- `model-alias-sync-status.json`: last outcome, proposed/added aliases, conflicts
  and next check timestamp. Runtime failures omit HTTP bodies and credentials.
- `model-alias-sync.lock`: kernel lock shared by manual and scheduled runs.
- `model-alias-backups/`: previous Antigravity mappings for changing batches.

Policy, state and mapping snapshots are private files and must not be committed.
Manual `--apply` remains available even when automatic scheduling is disabled.

Run `python test_sync_model_aliases.py` on Termux for the planning, concurrent
edit, rollback, idempotency, policy scheduling and real file-lock tests. The
tests use fake API responses and temporary paths and do not contact production.
