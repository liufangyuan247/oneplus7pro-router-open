//go:build android

package main

import (
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestRescueControlUsesOnlyFixtureSupervisorFIFO(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "cpa/supervise")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	fifo := filepath.Join(dir, "control")
	if err := syscall.Mkfifo(fifo, 0600); err != nil {
		t.Fatal(err)
	}
	reader, err := os.OpenFile(fifo, os.O_RDWR|syscall.O_NONBLOCK, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	for _, command := range []string{"d", "u"} {
		if err := runitControl(root, "cpa", command); err != nil {
			t.Fatal(err)
		}
		buffer := make([]byte, 1)
		n, err := reader.Read(buffer)
		if err != nil || n != 1 || string(buffer) != command {
			t.Fatalf("%d %s %v", n, buffer, err)
		}
	}
	if err := runitControl(root, "missing", "d"); err == nil {
		t.Fatal("missing supervisor accepted")
	}
}

func TestManualCPARescueDoesNotOverwriteMigrationRecovery(t *testing.T) {
	for _, kind := range []string{"pending-migration", "rolled-back-state", "malformed-journal"} {
		t.Run(kind, func(t *testing.T) {
			root, services := t.TempDir(), t.TempDir()
			id := strings.Repeat("a", 32)
			fixtureSlot(t, root, "cpa", id)
			os.Symlink(filepath.Join("releases", id), filepath.Join(root, "cpa/baseline"))
			path := filepath.Join(root, "cpa/pending.json")
			switch kind {
			case "pending-migration":
				atomicRecoveryJSON(path, map[string]any{"old": id, "new": id, "phase": "migration-prepared", "migration": map[string]any{"id": "migration-context"}})
			case "rolled-back-state":
				atomicRecoveryJSON(path, map[string]any{"old": id, "new": id, "phase": "prepared"})
				atomicRecoveryJSON(filepath.Join(root, "cpa/migration-state.json"), map[string]any{"isolated": false})
			case "malformed-journal":
				os.WriteFile(path, []byte("{partial"), 0600)
			}
			before, _ := os.ReadFile(path)
			if blocked, _ := cpaMigrationGuard(root); !blocked {
				t.Fatal("migration recovery context not guarded")
			}
			if err := rescueCPA(root, services, false); err == nil {
				t.Fatal("manual rescue should not replace migration context")
			}
			after, _ := os.ReadFile(path)
			if string(before) != string(after) {
				t.Fatal("manual rescue overwrote durable migration journal")
			}
			if err := rescueCPA(root, services, true); err != nil {
				t.Fatal("rescue-copy check must still be allowed", err)
			}
			after, _ = os.ReadFile(path)
			if string(before) != string(after) {
				t.Fatal("copy check modified migration state")
			}
		})
	}
	root := t.TempDir()
	os.MkdirAll(filepath.Join(root, "cpa"), 0755)
	atomicRecoveryJSON(filepath.Join(root, "cpa/migration-state.json"), map[string]any{"isolated": true})
	if blocked, message := cpaMigrationGuard(root); blocked {
		t.Fatal("completed migration blocked rescue", message)
	}
}
