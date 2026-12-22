//go:build android

package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func (r nativeRecoveryRuntime) updaterReady() error {
	pid, err := r.pid("studioos-updater")
	if err != nil {
		return err
	}
	lock := filepath.Join(r.home, "router-apps/studioos/updates/check.lock")
	expected, err := os.Stat(lock)
	if err != nil {
		return fmt.Errorf("updater lock unavailable")
	}
	fdroot := filepath.Join(r.procRoot(), strconv.FormatUint(uint64(pid), 10), "fd")
	entries, err := os.ReadDir(fdroot)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		actual, err := os.Stat(filepath.Join(fdroot, entry.Name()))
		if err == nil && os.SameFile(actual, expected) {
			file, err := os.Open(lock)
			if err != nil {
				return err
			}
			err = syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
			file.Close()
			if err == syscall.EWOULDBLOCK || err == syscall.EAGAIN {
				return nil
			}
			return fmt.Errorf("updater has not acquired its singleton lock")
		}
	}
	return fmt.Errorf("updater has not entered its main loop")
}

func updaterIdleMarkers(app string) error {
	for _, path := range []string{".maintenance-lock", "data/.update-drain", "updates/in-progress.json"} {
		if _, e := os.Lstat(filepath.Join(app, path)); !os.IsNotExist(e) {
			return fmt.Errorf("StudioOS maintenance is active or cannot be verified; worker retained")
		}
	}
	return nil
}

// Freeze only this maintenance worker before checking its transaction markers.
// The StudioOS application and its active operations are never signalled.
func (r nativeRecoveryRuntime) stopIdleUpdater() error {
	pid, err := r.pid("studioos-updater")
	if err != nil {
		return err
	}
	process := filepath.Join(r.procRoot(), strconv.FormatUint(uint64(pid), 10))
	executable, err := os.Stat(filepath.Join(process, "exe"))
	if err != nil {
		return err
	}
	matched := false
	for _, path := range []string{base + "/bin/python3.14", filepath.Join(r.root, "studioos-updater/current/bin/python3.14")} {
		info, e := os.Stat(path)
		if e == nil && os.SameFile(executable, info) {
			matched = true
		}
	}
	if !matched {
		return fmt.Errorf("updater process identity mismatch")
	}
	wchan, err := os.ReadFile(filepath.Join(process, "wchan"))
	if err != nil || strings.TrimSpace(string(wchan)) != "hrtimer_nanosleep" {
		return fmt.Errorf("updater is checking or applying an update; retry when idle")
	}
	if err := syscall.Kill(int(pid), syscall.SIGSTOP); err != nil {
		return err
	}
	resume := true
	defer func() {
		if resume {
			_ = syscall.Kill(int(pid), syscall.SIGCONT)
		}
	}()
	paused := false
	for deadline := time.Now().Add(time.Second); time.Now().Before(deadline); {
		status, e := os.ReadFile(filepath.Join(process, "status"))
		if e != nil {
			return e
		}
		if strings.Contains(string(status), "State:\tT") {
			paused = true
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if !paused {
		return fmt.Errorf("could not pause the idle updater")
	}
	app := filepath.Join(r.home, "router-apps/studioos")
	if err := updaterIdleMarkers(app); err != nil {
		return err
	}
	if err := runitControl(r.services, "studioos-updater", "d"); err != nil {
		return err
	}
	if err := syscall.Kill(int(pid), syscall.SIGCONT); err != nil && err != syscall.ESRCH {
		return err
	}
	resume = false
	for deadline := time.Now().Add(45 * time.Second); time.Now().Before(deadline); {
		status, e := os.ReadFile(filepath.Join(r.services, "studioos-updater/supervise/status"))
		if e == nil && len(status) >= 20 && status[19] == 0 {
			return nil
		}
		time.Sleep(100 * time.Millisecond)
	}
	return fmt.Errorf("updater did not stop; recovery journal retained")
}
