//go:build android

package main

import (
	"encoding/binary"
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

func TestUpdaterReadinessRequiresItsActualHeldLock(t *testing.T) {
	home := t.TempDir()
	services := filepath.Join(home, "services")
	proc := filepath.Join(home, "proc")
	statusDir := filepath.Join(services, "studioos-updater/supervise")
	lock := filepath.Join(home, "router-apps/studioos/updates/check.lock")
	for _, dir := range []string{statusDir, filepath.Dir(lock), filepath.Join(proc, "123/fd")} {
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatal(err)
		}
	}
	status := make([]byte, 20)
	binary.LittleEndian.PutUint32(status[12:16], 123)
	status[19] = 1
	if err := os.WriteFile(filepath.Join(statusDir, "status"), status, 0600); err != nil {
		t.Fatal(err)
	}
	f, err := os.OpenFile(lock, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err := os.Symlink(lock, filepath.Join(proc, "123/fd/3")); err != nil {
		t.Fatal(err)
	}
	r := nativeRecoveryRuntime{services: services, home: home, proc: proc}
	if r.updaterReady() == nil {
		t.Fatal("unlocked worker was accepted")
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		t.Fatal(err)
	}
	if err := r.updaterReady(); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(proc, "123/fd/3")); err != nil {
		t.Fatal(err)
	}
	if r.updaterReady() == nil {
		t.Fatal("another process's lock was accepted")
	}
}

func TestUpdaterMaintenanceMarkersPreventStopping(t *testing.T) {
	app := t.TempDir()
	if err := updaterIdleMarkers(app); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{".maintenance-lock", "data/.update-drain", "updates/in-progress.json"} {
		path := filepath.Join(app, name)
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("busy"), 0600); err != nil {
			t.Fatal(err)
		}
		if updaterIdleMarkers(app) == nil {
			t.Fatalf("active marker %s ignored", name)
		}
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
	}
}
