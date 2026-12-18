package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func fixtureSlot(t *testing.T, root, name, id string) string {
	t.Helper()
	slot := filepath.Join(root, name, "releases", id)
	if err := os.MkdirAll(filepath.Join(slot, "bin"), 0755); err != nil {
		t.Fatal(err)
	}
	files := map[string]string{}
	for _, relative := range []string{"run", "bin/app"} {
		contents := []byte(id + relative)
		if err := os.WriteFile(filepath.Join(slot, relative), contents, 0755); err != nil {
			t.Fatal(err)
		}
		sum := sha256.Sum256(contents)
		files[relative] = hex.EncodeToString(sum[:])
	}
	raw, _ := json.Marshal(recoveryManifest{ID: id, Service: name, Binary: "bin/app", Files: files})
	if err := os.WriteFile(filepath.Join(slot, "manifest.json"), raw, 0644); err != nil {
		t.Fatal(err)
	}
	return slot
}

func TestRecoveryTransactionPhases(t *testing.T) {
	for _, phase := range []string{"prepared", "switched", "committed"} {
		t.Run(phase, func(t *testing.T) {
			root, services := t.TempDir(), t.TempDir()
			old, next := strings.Repeat("a", 32), strings.Repeat("b", 32)
			fixtureSlot(t, root, "rclone", old)
			fixtureSlot(t, root, "rclone", next)
			os.MkdirAll(filepath.Join(services, "rclone"), 0755)
			base := filepath.Join(root, "rclone")
			if err := atomicRecoveryJSON(filepath.Join(base, "pending.json"), recoveryJournal{Old: old, New: next, Phase: phase}); err != nil {
				t.Fatal(err)
			}
			if err := recoverAll(root, services); err != nil {
				t.Fatal(err)
			}
			link, err := os.Readlink(filepath.Join(base, "current"))
			if err != nil {
				t.Fatal(err)
			}
			want := old
			if phase == "committed" {
				want = next
			}
			if filepath.Base(link) != want {
				t.Fatalf("selected %s, want %s", link, want)
			}
			journal, err := readRecoveryJournal(filepath.Join(base, "pending.json"))
			if err != nil || journal.Phase != "recovery-verifying" || journal.Selected != want {
				t.Fatalf("readiness was not left pending: %+v %v", journal, err)
			}
		})
	}
}

func TestCorruptCandidateFallsBackAndIsolatesOnlyBrokenApp(t *testing.T) {
	root, services := t.TempDir(), t.TempDir()
	old, next := strings.Repeat("a", 32), strings.Repeat("b", 32)
	for _, name := range []string{"rclone", "openlist"} {
		fixtureSlot(t, root, name, old)
		slot := fixtureSlot(t, root, name, next)
		os.WriteFile(filepath.Join(slot, "bin/app"), []byte("corrupt"), 0755)
		os.MkdirAll(filepath.Join(services, name), 0755)
		atomicRecoveryJSON(filepath.Join(root, name, "pending.json"), recoveryJournal{Old: old, New: next, Phase: "committed"})
	}
	os.WriteFile(filepath.Join(root, "openlist", "releases", old, "run"), []byte("also corrupt"), 0755)
	if err := recoverAll(root, services); err != nil {
		t.Fatal(err)
	}
	link, _ := os.Readlink(filepath.Join(root, "rclone", "current"))
	if filepath.Base(link) != old {
		t.Fatal("no fallback")
	}
	if _, err := os.Stat(filepath.Join(services, "openlist", "down")); err != nil {
		t.Fatal("broken app not isolated")
	}
	if _, err := os.Stat(filepath.Join(services, "rclone", "down")); !os.IsNotExist(err) {
		t.Fatal("healthy app isolated")
	}
	entries, _ := os.ReadDir(services)
	if len(entries) != 2 {
		t.Fatal("touched unrelated service")
	}
}

func TestReleaseRejectsSymlinkAndUnexpectedFiles(t *testing.T) {
	for _, kind := range []string{"extra", "symlink", "traversal"} {
		t.Run(kind, func(t *testing.T) {
			root := t.TempDir()
			id := strings.Repeat("a", 32)
			slot := fixtureSlot(t, root, "rclone", id)
			if err := validSlot(root, "rclone", id); err != nil {
				t.Fatal(err)
			}
			switch kind {
			case "extra":
				os.WriteFile(filepath.Join(slot, "extra"), []byte("extra"), 0644)
			case "symlink":
				os.Remove(filepath.Join(slot, "run"))
				if err := os.Symlink(filepath.Join(slot, "bin/app"), filepath.Join(slot, "run")); err != nil {
					t.Fatal(err)
				}
			case "traversal":
				raw, _ := os.ReadFile(filepath.Join(slot, "manifest.json"))
				var m recoveryManifest
				json.Unmarshal(raw, &m)
				m.Files["../external"] = "bad"
				atomicRecoveryJSON(filepath.Join(slot, "manifest.json"), m)
			}
			if validSlot(root, "rclone", id) == nil {
				t.Fatal("accepted corrupt release")
			}
		})
	}
}

func TestLostPreparationAndProtectedServiceUntouched(t *testing.T) {
	root, services := t.TempDir(), t.TempDir()
	base := filepath.Join(root, "cpa")
	os.MkdirAll(base, 0755)
	atomicRecoveryJSON(filepath.Join(base, "task.json"), map[string]any{"running": true, "phase": "PREPARING"})
	protected := filepath.Join(services, "kms")
	os.MkdirAll(protected, 0755)
	os.WriteFile(filepath.Join(protected, "run"), []byte("do not modify"), 0700)
	if err := recoverAll(root, services); err != nil {
		t.Fatal(err)
	}
	raw, _ := os.ReadFile(filepath.Join(base, "task.json"))
	var state map[string]any
	json.Unmarshal(raw, &state)
	if state["running"] != false || state["phase"] != "FAILED" {
		t.Fatal("stale task still running")
	}
	entries, _ := os.ReadDir(protected)
	if len(entries) != 1 {
		t.Fatal("protected service changed")
	}
	raw, _ = os.ReadFile(filepath.Join(protected, "run"))
	if string(raw) != "do not modify" {
		t.Fatal("protected service changed")
	}
}

func TestRescueSelectionRejectsCorruptPreviousAndUsesBaseline(t *testing.T) {
	root := t.TempDir()
	old, next := strings.Repeat("a", 32), strings.Repeat("b", 32)
	fixtureSlot(t, root, "cpa", old)
	bad := fixtureSlot(t, root, "cpa", next)
	os.Symlink(filepath.Join("releases", old), filepath.Join(root, "cpa/baseline"))
	os.Symlink(filepath.Join("releases", next), filepath.Join(root, "cpa/previous"))
	if got, err := rescueSlot(root, "cpa"); err != nil || got != next {
		t.Fatalf("%s: %v", got, err)
	}
	os.WriteFile(filepath.Join(bad, "run"), []byte("damaged"), 0755)
	if got, err := rescueSlot(root, "cpa"); err != nil || got != old {
		t.Fatalf("%s: %v", got, err)
	}
	os.Remove(filepath.Join(root, "cpa/baseline"))
	if _, err := rescueSlot(root, "cpa"); err == nil {
		t.Fatal("accepted corrupt rescue slot")
	}
}

func TestCorruptJournalDoesNotBlockOtherServiceRecovery(t *testing.T) {
	root, services := t.TempDir(), t.TempDir()
	id := strings.Repeat("a", 32)
	fixtureSlot(t, root, "rclone", id)
	for _, name := range []string{"cpa", "rclone"} {
		os.MkdirAll(filepath.Join(root, name), 0755)
		os.MkdirAll(filepath.Join(services, name), 0755)
	}
	os.WriteFile(filepath.Join(root, "cpa/pending.json"), []byte("{partial"), 0644)
	atomicRecoveryJSON(filepath.Join(root, "rclone/pending.json"), recoveryJournal{Old: id, New: id, Phase: "prepared"})
	if err := recoverAll(root, services); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(services, "cpa/down")); err != nil {
		t.Fatal("corrupt journal not isolated")
	}
	if link, err := os.Readlink(filepath.Join(root, "rclone/current")); err != nil || filepath.Base(link) != id {
		t.Fatalf("healthy recovery blocked: %s %v", link, err)
	}
}
