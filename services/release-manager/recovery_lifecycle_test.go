package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

type fixtureRuntime struct {
	root       string
	available  map[string]bool
	running    map[string]string
	ready      map[string]bool
	stopErrors map[string]error
	original   map[string]recoveryMigration
	events     []string
}

func newFixtureRuntime(root string) *fixtureRuntime {
	return &fixtureRuntime{root: root, available: map[string]bool{}, running: map[string]string{}, ready: map[string]bool{}, stopErrors: map[string]error{}, original: map[string]recoveryMigration{}}
}
func (r *fixtureRuntime) Available(name string) bool { return r.available[name] }
func (r *fixtureRuntime) Matches(name, id string) error {
	if r.running[name] != id {
		return errors.New("selected executable is not running")
	}
	return nil
}
func (r *fixtureRuntime) Stop(name string) error {
	if err := r.stopErrors[name]; err != nil {
		return err
	}
	r.events = append(r.events, "stop:"+name)
	r.running[name] = ""
	return nil
}
func (r *fixtureRuntime) Resume(name string) error {
	link, err := os.Readlink(filepath.Join(r.root, name, "current"))
	if err != nil {
		return err
	}
	r.running[name] = filepath.Base(link)
	if migration, ok := r.original[name]; ok {
		r.running[name] = "original:" + migration.Baseline
	}
	r.events = append(r.events, "resume:"+name)
	return nil
}
func (r *fixtureRuntime) Ready(name, id string) error {
	if err := r.Matches(name, id); err != nil {
		return err
	}
	if !r.ready[name] {
		return errors.New("endpoint still initializing")
	}
	return nil
}

func recoveryFixture(t *testing.T, name, phase string) (string, string, string, string) {
	t.Helper()
	root, services := t.TempDir(), t.TempDir()
	old, next := strings.Repeat("a", 32), strings.Repeat("b", 32)
	fixtureSlot(t, root, name, old)
	fixtureSlot(t, root, name, next)
	if err := os.MkdirAll(filepath.Join(services, name), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join("releases", next), filepath.Join(root, name, "current")); err != nil {
		t.Fatal(err)
	}
	if err := atomicRecoveryJSON(filepath.Join(root, name, "pending.json"), recoveryJournal{Old: old, New: next, Phase: phase}); err != nil {
		t.Fatal(err)
	}
	if err := atomicRecoveryJSON(filepath.Join(root, name, "task.json"), map[string]any{"id": "preserved-job-id", "action": "upgrade", "running": true, "phase": "SWITCHING"}); err != nil {
		t.Fatal(err)
	}
	return root, services, old, next
}

func readFixtureTask(t *testing.T, root, name string) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(root, name, "task.json"))
	if err != nil {
		t.Fatal(err)
	}
	var task map[string]any
	if err = json.Unmarshal(raw, &task); err != nil {
		t.Fatal(err)
	}
	return task
}

func TestColdStartRecoveryWaitsForRealReadinessAndPreservesJobIdentity(t *testing.T) {
	root, services, old, _ := recoveryFixture(t, "cpa", "switched")
	boot := newFixtureRuntime(root)
	if err := recoverAndVerify(root, services, boot, false); err != nil {
		t.Fatal(err)
	}
	task := readFixtureTask(t, root, "cpa")
	if task["phase"] != "RECOVERING" || task["running"] != true || task["ok"] != false {
		t.Fatalf("premature completion: %+v", task)
	}
	if len(boot.events) != 0 {
		t.Fatal("boot recovery signaled unavailable supervisors")
	}
	// A new process sees only persisted state after the simulated cold start.
	live := newFixtureRuntime(root)
	live.available["cpa"] = true
	live.running["cpa"] = old
	if err := recoverAndVerify(root, services, live, true); err != nil {
		t.Fatal(err)
	}
	if task = readFixtureTask(t, root, "cpa"); task["phase"] != "RECOVERING" || task["ok"] != false {
		t.Fatalf("HTTP failure reported success: %+v", task)
	}
	live.ready["cpa"] = true
	if err := recoverAndVerify(root, services, live, true); err != nil {
		t.Fatal(err)
	}
	task = readFixtureTask(t, root, "cpa")
	if task["phase"] != "RECOVERED" || task["ok"] != true || task["running"] != false || task["id"] != "preserved-job-id" {
		t.Fatalf("readiness not persisted: %+v", task)
	}
	if _, err := os.Stat(filepath.Join(root, "cpa/pending.json")); !os.IsNotExist(err) {
		t.Fatal("successful recovery still blocks releases")
	}
	if _, err := os.Stat(filepath.Join(root, "cpa/recovered-journal.json")); err != nil {
		t.Fatal("recovery evidence missing")
	}
	if len(live.events) != 0 {
		t.Fatalf("already running baseline was unnecessarily restarted: %v", live.events)
	}
}

func TestLiveRecoveryStopsWrongProcessOnceAndRetriesWithoutRestartLoop(t *testing.T) {
	root, services, old, next := recoveryFixture(t, "openlist", "switched")
	runtime := newFixtureRuntime(root)
	runtime.available["openlist"] = true
	runtime.running["openlist"] = next
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if runtime.running["openlist"] != old || !reflect.DeepEqual(runtime.events, []string{"stop:openlist", "resume:openlist"}) {
		t.Fatalf("wrong transition: %v", runtime.events)
	}
	for i := 0; i < 3; i++ {
		if err := recoverAndVerify(root, services, runtime, true); err != nil {
			t.Fatal(err)
		}
	}
	if len(runtime.events) != 2 {
		t.Fatalf("initializing service restarted repeatedly: %v", runtime.events)
	}
	runtime.ready["openlist"] = true
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if readFixtureTask(t, root, "openlist")["ok"] != true {
		t.Fatal("verified result not persisted")
	}
}

func TestInterruptedPreparedStageDoesNotRestartCorrectCPA(t *testing.T) {
	root, services, old, _ := recoveryFixture(t, "cpa", "prepared")
	runtime := newFixtureRuntime(root)
	runtime.available["cpa"] = true
	runtime.running["cpa"] = old
	runtime.ready["cpa"] = true
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if len(runtime.events) != 0 {
		t.Fatalf("existing CPA was interrupted: %v", runtime.events)
	}
	if readFixtureTask(t, root, "cpa")["ok"] != true {
		t.Fatal("baseline not verified")
	}
}

func TestRecoveryTimeoutIsDurableAndDoesNotSpinWritesOrRestart(t *testing.T) {
	root, services, _, next := recoveryFixture(t, "openlist", "switched")
	runtime := newFixtureRuntime(root)
	runtime.available["openlist"] = true
	runtime.running["openlist"] = next
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(root, "openlist/pending.json")
	journal, err := readRecoveryJournal(path)
	if err != nil {
		t.Fatal(err)
	}
	journal.RecoveryDeadline = time.Now().UTC().Add(-time.Second).Format(time.RFC3339Nano)
	atomicRecoveryJSON(path, journal)
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	task := readFixtureTask(t, root, "openlist")
	if task["phase"] != "FAILED" || task["running"] != false || task["ok"] != false {
		t.Fatalf("timeout hidden: %+v", task)
	}
	before, _ := os.ReadFile(path)
	stateBefore, _ := os.ReadFile(filepath.Join(root, "openlist/task.json"))
	events := len(runtime.events)
	for i := 0; i < 4; i++ {
		if err := recoverAndVerify(root, services, runtime, true); err != nil {
			t.Fatal(err)
		}
	}
	after, _ := os.ReadFile(path)
	stateAfter, _ := os.ReadFile(filepath.Join(root, "openlist/task.json"))
	if !reflect.DeepEqual(before, after) || !reflect.DeepEqual(stateBefore, stateAfter) || len(runtime.events) != events {
		t.Fatal("failed recovery was retried destructively")
	}
}

func TestRecoveryStopFailurePreservesActivePointerAndOtherServiceContinues(t *testing.T) {
	root, services, old, next := recoveryFixture(t, "rclone", "switched")
	fixtureSlot(t, root, "openlist", old)
	os.MkdirAll(filepath.Join(services, "openlist"), 0755)
	atomicRecoveryJSON(filepath.Join(root, "openlist/pending.json"), recoveryJournal{Old: old, New: old, Phase: "prepared"})
	runtime := newFixtureRuntime(root)
	runtime.available["rclone"] = true
	runtime.running["rclone"] = next
	runtime.stopErrors["rclone"] = errors.New("active transfer")
	runtime.available["openlist"] = true
	runtime.running["openlist"] = old
	runtime.ready["openlist"] = true
	if err := recoverAndVerify(root, services, runtime, true); err == nil {
		t.Fatal("busy Rclone was not reported")
	}
	if link, _ := os.Readlink(filepath.Join(root, "rclone/current")); filepath.Base(link) != next {
		t.Fatal("busy Rclone pointer changed")
	}
	if journal, _ := readRecoveryJournal(filepath.Join(root, "rclone/pending.json")); journal.Phase != "switched" {
		t.Fatal("busy Rclone journal overwritten")
	}
	if readFixtureTask(t, root, "openlist")["ok"] != true {
		t.Fatal("unrelated recovery was blocked")
	}
	if len(runtime.events) != 0 {
		t.Fatalf("busy or already-correct services were interrupted: %v", runtime.events)
	}
}

func TestSuccessCheckpointSurvivesInterruptionWithoutRevertingPointer(t *testing.T) {
	root, services, old, next := recoveryFixture(t, "cpa", "committed")
	journal := recoveryJournal{Old: old, New: next, Phase: "recovery-ready", Selected: next, ResumeRequested: true}
	atomicRecoveryJSON(filepath.Join(root, "cpa/pending.json"), journal)
	runtime := newFixtureRuntime(root)
	runtime.available["cpa"] = true
	runtime.running["cpa"] = next
	runtime.ready["cpa"] = true
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if link, _ := os.Readlink(filepath.Join(root, "cpa/current")); filepath.Base(link) != next {
		t.Fatal("committed candidate was reverted")
	}
	if len(runtime.events) != 0 {
		t.Fatal("checkpoint recovery restarted a verified service")
	}
	if readFixtureTask(t, root, "cpa")["ok"] != true {
		t.Fatal("checkpoint did not converge")
	}
}

func TestRecoveryDoesNotEnableDisabledServiceOrTouchProtectedService(t *testing.T) {
	root, services, _, _ := recoveryFixture(t, "openlist", "switched")
	os.WriteFile(filepath.Join(services, "openlist/down"), []byte("intentionally disabled"), 0600)
	protected := filepath.Join(services, "kms")
	os.MkdirAll(protected, 0700)
	os.WriteFile(filepath.Join(protected, "run"), []byte("protected fixture"), 0700)
	runtime := newFixtureRuntime(root)
	if err := recoverAndVerify(root, services, runtime, true); err != nil {
		t.Fatal(err)
	}
	if len(runtime.events) != 0 {
		t.Fatal("disabled service signaled")
	}
	if task := readFixtureTask(t, root, "openlist"); task["phase"] != "FAILED" || task["ok"] != false {
		t.Fatal("disabled service falsely ready")
	}
	if raw, _ := os.ReadFile(filepath.Join(services, "openlist/down")); string(raw) != "intentionally disabled" {
		t.Fatal("disabled flag altered")
	}
	if raw, _ := os.ReadFile(filepath.Join(protected, "run")); string(raw) != "protected fixture" {
		t.Fatal("protected service changed")
	}
	if entries, _ := os.ReadDir(protected); len(entries) != 1 {
		t.Fatal("protected state altered")
	}
	if allowedRecoveryService("kms") || allowedRecoveryService("vlmcsd") || allowedRecoveryService("../../kms") {
		t.Fatal("protected/invalid service allowed")
	}
}
