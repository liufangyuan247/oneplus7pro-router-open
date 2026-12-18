package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func (r *fixtureRuntime) RestoreMigration(name string, migration recoveryMigration) error {
	_, source, err := migrationBackup(r.root, name, migration)
	if err != nil {
		return err
	}
	digest, err := sha256File(migration.OriginalExecutable)
	if err != nil || digest != migration.OriginalExecutableSHA256 {
		return errors.New("original executable changed")
	}
	data, err := os.ReadFile(source)
	if err != nil {
		return err
	}
	// Fixture root only. No native launcher paths or live services are used.
	services := filepath.Join(r.root, "fixture-services")
	if err = os.WriteFile(filepath.Join(services, name, "run"), data, 0700); err != nil {
		return err
	}
	r.original[name] = migration
	return nil
}
func (r *fixtureRuntime) MatchesOriginal(name string, migration recoveryMigration) error {
	if r.running[name] != "original:"+migration.Baseline {
		return errors.New("original process not running")
	}
	digest, err := sha256File(migration.OriginalExecutable)
	if err != nil || digest != migration.OriginalExecutableSHA256 {
		return errors.New("original process digest differs")
	}
	return nil
}
func (r *fixtureRuntime) ReadyOriginal(name string, migration recoveryMigration) error {
	if err := r.MatchesOriginal(name, migration); err != nil {
		return err
	}
	if !r.ready[name] {
		return errors.New("original endpoint not ready")
	}
	return nil
}

func migrationFixture(t *testing.T, phase string) (string, string, string, recoveryMigration) {
	t.Helper()
	root := t.TempDir()
	services := filepath.Join(root, "fixture-services")
	name := "cpa"
	id := strings.Repeat("a", 32)
	migrationID := strings.Repeat("c", 32)
	slot := fixtureSlot(t, root, name, id)
	os.MkdirAll(filepath.Join(services, name), 0700)
	old := []byte("original launcher fixture")
	os.WriteFile(filepath.Join(services, name, "run"), []byte("partially switched launcher"), 0700)
	backup := filepath.ToSlash(filepath.Join("migration-backups", name, migrationID, "run.original"))
	os.MkdirAll(filepath.Dir(filepath.Join(root, backup)), 0700)
	os.WriteFile(filepath.Join(root, backup), old, 0600)
	checksum, _ := sha256File(filepath.Join(root, backup))
	original := filepath.Join(root, "original-executable")
	data, _ := os.ReadFile(filepath.Join(slot, "bin/app"))
	os.WriteFile(original, data, 0700)
	binarySHA, _ := sha256File(original)
	migration := recoveryMigration{SchemaVersion: 1, ID: migrationID, Service: name, Baseline: id, OriginalExecutable: original, OriginalExecutableSHA256: binarySHA, Launchers: []recoveryLauncher{{Target: "run", Backup: backup, SHA256: checksum, UID: 0, GID: 0, Mode: 0700}}}
	os.Symlink(filepath.Join("releases", id), filepath.Join(root, name, "current"))
	atomicRecoveryJSON(filepath.Join(root, name, "pending.json"), recoveryJournal{Old: id, New: id, Phase: phase, Migration: &migration})
	atomicRecoveryJSON(filepath.Join(root, name, "task.json"), map[string]any{"phase": "QUEUED", "running": true, "id": "migration-fixture-job"})
	return root, services, id, migration
}

func TestColdStartBeforeMigrationWorkerRestoresOriginalLauncherAndReadiness(t *testing.T) {
	root, services, id, migration := migrationFixture(t, "migration-prepared")
	boot := newFixtureRuntime(root)
	if err := recoverAndVerify(root, services, boot, false); err != nil {
		t.Fatal(err)
	}
	if raw, _ := os.ReadFile(filepath.Join(services, "cpa/run")); string(raw) != "original launcher fixture" {
		t.Fatal("partially replaced launcher survived recovery")
	}
	if len(boot.events) != 0 {
		t.Fatal("cold-start fixture signaled a supervisor")
	}
	task := readFixtureTask(t, root, "cpa")
	if task["phase"] != "RECOVERING" || task["ok"] != false {
		t.Fatal("service was declared ready before a real process")
	}
	// Simulate boot's normal service startup and a separate recovery process.
	live := newFixtureRuntime(root)
	live.available["cpa"] = true
	live.running["cpa"] = "original:" + id
	live.ready["cpa"] = true
	if err := recoverAndVerify(root, services, live, true); err != nil {
		t.Fatal(err)
	}
	task = readFixtureTask(t, root, "cpa")
	if task["phase"] != "ROLLED_BACK" || task["ok"] != false || task["serviceReady"] != true || task["migrationRolledBack"] != true {
		t.Fatalf("incomplete migration falsely succeeded: %+v", task)
	}
	var state map[string]any
	raw, _ := os.ReadFile(filepath.Join(root, "cpa/migration-state.json"))
	json.Unmarshal(raw, &state)
	if state["isolated"] != false || state["baseline"] != migration.Baseline {
		t.Fatal("ordinary updates were not blocked after launcher rollback")
	}
	if _, err := os.Stat(filepath.Join(root, "cpa/pending.json")); !os.IsNotExist(err) {
		t.Fatal("verified original service remains pending")
	}
	if len(live.events) != 0 {
		t.Fatal("already running original CPA was interrupted")
	}
}

func TestInterruptedLiveMigrationRestartsOnlyWrongVersionThenValidatesOriginal(t *testing.T) {
	root, services, id, _ := migrationFixture(t, "switched")
	live := newFixtureRuntime(root)
	live.available["cpa"] = true
	live.running["cpa"] = id
	live.ready["cpa"] = true
	if err := recoverAndVerify(root, services, live, true); err != nil {
		t.Fatal(err)
	}
	if len(live.events) != 2 || live.events[0] != "stop:cpa" || live.events[1] != "resume:cpa" {
		t.Fatalf("invalid launcher recovery sequence: %v", live.events)
	}
	if readFixtureTask(t, root, "cpa")["serviceReady"] != true {
		t.Fatal("original service not checked")
	}
}

func TestCommittedMigrationKeepsPrivateLauncherAndMarksIsolation(t *testing.T) {
	root, services, id, _ := migrationFixture(t, "committed")
	live := newFixtureRuntime(root)
	live.available["cpa"] = true
	live.running["cpa"] = id
	live.ready["cpa"] = true
	if err := recoverAndVerify(root, services, live, true); err != nil {
		t.Fatal(err)
	}
	if raw, _ := os.ReadFile(filepath.Join(services, "cpa/run")); string(raw) != "partially switched launcher" {
		t.Fatal("committed private launcher was reverted")
	}
	if task := readFixtureTask(t, root, "cpa"); task["phase"] != "RECOVERED" || task["ok"] != true {
		t.Fatalf("committed migration not verified: %+v", task)
	}
	var state map[string]any
	raw, _ := os.ReadFile(filepath.Join(root, "cpa/migration-state.json"))
	json.Unmarshal(raw, &state)
	if state["isolated"] != true {
		t.Fatal("committed isolation state missing")
	}
	if len(live.events) != 0 {
		t.Fatal("healthy committed CPA restarted")
	}
}

func TestMigrationRecoveryRejectsBackupTraversalAndChangedOriginal(t *testing.T) {
	for _, kind := range []string{"traversal", "corrupt-backup", "changed-executable"} {
		t.Run(kind, func(t *testing.T) {
			root, services, _, migration := migrationFixture(t, "migration-prepared")
			switch kind {
			case "traversal":
				migration.Launchers[0].Backup = "../../kms/run"
			case "corrupt-backup":
				os.WriteFile(filepath.Join(root, migration.Launchers[0].Backup), []byte("bad"), 0600)
			case "changed-executable":
				os.WriteFile(migration.OriginalExecutable, []byte("different program"), 0700)
			}
			journal, _ := readRecoveryJournal(filepath.Join(root, "cpa/pending.json"))
			journal.Migration = &migration
			atomicRecoveryJSON(filepath.Join(root, "cpa/pending.json"), journal)
			runtime := newFixtureRuntime(root)
			runtime.available["cpa"] = true
			if err := recoverAndVerify(root, services, runtime, true); err == nil {
				t.Fatal("unsafe original launcher recovery accepted")
			}
			if raw, _ := os.ReadFile(filepath.Join(services, "cpa/run")); string(raw) != "partially switched launcher" {
				t.Fatal("unverified backup was installed")
			}
			if len(runtime.events) != 0 {
				t.Fatal("failed backup validation signaled service")
			}
		})
	}
}

func TestLegacyUnverifiedRecoveryIsUpgradedToActualReadinessCheck(t *testing.T) {
	root, services, id, _ := recoveryFixture(t, "cpa", "prepared")
	os.Remove(filepath.Join(root, "cpa/pending.json"))
	os.Remove(filepath.Join(root, "cpa/current"))
	os.Symlink(filepath.Join("releases", id), filepath.Join(root, "cpa/current"))
	atomicRecoveryJSON(filepath.Join(root, "cpa/task.json"), map[string]any{"phase": "RECOVERED", "running": false, "ok": false, "id": "legacy-fixture"})
	runtime := newFixtureRuntime(root)
	runtime.available["cpa"] = true
	runtime.running["cpa"] = id
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if task := readFixtureTask(t, root, "cpa"); task["phase"] != "RECOVERING" || task["running"] != true {
		t.Fatalf("legacy status falsely ready or permanently stale: %+v", task)
	}
	runtime.ready["cpa"] = true
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if task := readFixtureTask(t, root, "cpa"); task["phase"] != "RECOVERED" || task["ok"] != true || task["id"] != "legacy-fixture" {
		t.Fatalf("legacy readiness did not converge: %+v", task)
	}
	if len(runtime.events) != 0 {
		t.Fatal("legacy verification restarted CPA")
	}
}
