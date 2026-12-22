//go:build android

// A fixed-purpose launcher: private mounts and no capabilities before executing
// the root-owned bundle preparer. It never mounts or changes the host namespace.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"
)

const base = "/data/data/com.termux/files/usr"

func fail(err error) { fmt.Fprintln(os.Stderr, err); os.Exit(1) }

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--stop-idle-updater" {
		if os.Geteuid() != 0 {
			fail(fmt.Errorf("root required"))
		}
		r := nativeRecoveryRuntime{root: "/data/local/router-releases", services: "/data/data/com.termux/files/home/router-stack/services", home: "/data/data/com.termux/files/home"}
		if err := r.stopIdleUpdater(); err != nil {
			fail(err)
		}
		return
	}
	if len(os.Args) == 3 && os.Args[1] == "--check-service" {
		result := map[string]any{"service": os.Args[2], "ready": false}
		respond := func(err error) {
			if err != nil {
				result["error"] = err.Error()
			}
			_ = json.NewEncoder(os.Stdout).Encode(result)
			if err != nil {
				os.Exit(1)
			}
		}
		if os.Geteuid() != 0 || !allowedRecoveryService(os.Args[2]) {
			respond(fmt.Errorf("root and a fixed service required"))
			return
		}
		root, services, home := "/data/local/router-releases", "/data/data/com.termux/files/home/router-stack/services", "/data/data/com.termux/files/home"
		link, err := os.Readlink(filepath.Join(root, os.Args[2], "current"))
		if err != nil {
			respond(err)
			return
		}
		id := filepath.Base(link)
		if filepath.Clean(link) != filepath.Join("releases", id) {
			respond(fmt.Errorf("invalid selected pointer"))
			return
		}
		runtime := nativeRecoveryRuntime{root: root, services: services, home: home}
		manifest, err := runtime.selectedManifest(os.Args[2], id)
		if err != nil {
			respond(err)
			return
		}
		if err := runtime.Ready(os.Args[2], id); err != nil {
			respond(err)
			return
		}
		result["ready"] = true
		result["release"] = id
		result["version"] = manifest.Version
		respond(nil)
		return
	}
	if len(os.Args) == 2 && (os.Args[1] == "--rescue-cpa" || os.Args[1] == "--check-rescue-cpa") {
		if os.Geteuid() != 0 {
			fail(fmt.Errorf("root required"))
		}
		if err := rescueCPA("/data/local/router-releases", "/data/data/com.termux/files/home/router-stack/services", os.Args[1] == "--check-rescue-cpa"); err != nil {
			fail(err)
		}
		return
	}
	if len(os.Args) == 2 && (os.Args[1] == "--recover" || os.Args[1] == "--recover-live") {
		if os.Geteuid() != 0 {
			fail(fmt.Errorf("root required"))
		}
		lock, err := os.OpenFile("/data/local/router-releases/transaction.lock", os.O_CREATE|os.O_RDWR, 0600)
		if err != nil {
			fail(err)
		}
		defer lock.Close()
		if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
			return
		}
		root, services := "/data/local/router-releases", "/data/data/com.termux/files/home/router-stack/services"
		runtime := nativeRecoveryRuntime{root: root, services: services, home: "/data/data/com.termux/files/home"}
		if err := recoverAndVerify(root, services, runtime, os.Args[1] == "--recover-live"); err != nil {
			fail(err)
		}
		return
	}
	if len(os.Args) != 3 || os.Geteuid() != 0 {
		fail(fmt.Errorf("fixed service and job arguments required"))
	}
	if !allowedRecoveryService(os.Args[1]) || len(os.Args[2]) != 32 {
		fail(fmt.Errorf("unsupported service or job"))
	}
	for _, c := range os.Args[2] {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			fail(fmt.Errorf("invalid job"))
		}
	}
	runtime.LockOSThread()
	if err := syscall.Unshare(syscall.CLONE_NEWNS); err != nil {
		fail(fmt.Errorf("private namespace: %w", err))
	}
	if err := syscall.Mount("", "/", "", syscall.MS_REC|syscall.MS_PRIVATE, ""); err != nil {
		fail(fmt.Errorf("private propagation: %w", err))
	}
	if err := syscall.Mount(base, base, "", syscall.MS_BIND, ""); err != nil {
		fail(fmt.Errorf("base bind: %w", err))
	}
	self, err := os.Executable()
	if err != nil {
		fail(err)
	}
	manager := filepath.Clean(filepath.Join(filepath.Dir(self), "..", "manager", "release-manager.py"))
	masked := map[string]bool{}
	for _, path := range []string{base + "/bin/su", "/system/bin/su", "/system/xbin/su", "/sbin/su", "/debug_ramdisk/su", "/sbin/magisk", "/debug_ramdisk/magisk"} {
		target, err := filepath.EvalSymlinks(path)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			fail(err)
		}
		if masked[target] {
			continue
		}
		if err := syscall.Mount(self, target, "", syscall.MS_BIND, ""); err != nil {
			fail(fmt.Errorf("mask privileged helper: %w", err))
		}
		masked[target] = true
	}
	if err := syscall.Mount("", base, "", syscall.MS_BIND|syscall.MS_REMOUNT|syscall.MS_RDONLY, ""); err != nil {
		fail(fmt.Errorf("base read-only: %w", err))
	}
	// No privilege regain or namespace remount through an accidental subprocess.
	if _, _, e := syscall.Syscall6(syscall.SYS_PRCTL, 28, 15, 0, 0, 0, 0); e != 0 {
		fail(fmt.Errorf("securebits: %w", e))
	} // locked NOROOT / NO_SETUID_FIXUP
	for cap := uintptr(0); cap < 64; cap++ {
		_, _, e := syscall.Syscall6(syscall.SYS_PRCTL, 24, cap, 0, 0, 0, 0)
		if e != 0 && e != syscall.EINVAL {
			fail(fmt.Errorf("bounding cap %d: %w", cap, e))
		}
	}
	info, err := os.Stat("/data/data/com.termux/files/home")
	if err != nil {
		fail(err)
	}
	uid := int(info.Sys().(*syscall.Stat_t).Uid)
	if err := syscall.Setgroups([]int{3003}); err != nil {
		fail(err)
	}
	if err := syscall.Setgid(uid); err != nil {
		fail(err)
	}
	if err := syscall.Setuid(uid); err != nil {
		fail(err)
	}
	header := struct {
		Version uint32
		PID     int32
	}{0x20080522, 0}
	data := [2]struct{ Effective, Permitted, Inheritable uint32 }{}
	if _, _, e := syscall.RawSyscall(syscall.SYS_CAPSET, uintptr(unsafe.Pointer(&header)), uintptr(unsafe.Pointer(&data)), 0); e != 0 {
		fail(fmt.Errorf("capset: %w", e))
	}
	if _, _, e := syscall.Syscall6(syscall.SYS_PRCTL, 38, 1, 0, 0, 0, 0); e != 0 {
		fail(e)
	}
	env := []string{"HOME=/data/data/com.termux/files/home", "PREFIX=" + base, "PATH=" + base + "/bin:/system/bin", "PYTHONDONTWRITEBYTECODE=1", "ROUTER_PREPARER_SANDBOX=1", "TMPDIR=/data/local/router-releases/jobs/" + os.Args[2] + "/tmp"}
	if err := syscall.Exec(base+"/bin/python", []string{base + "/bin/python", "-I", "-B", manager, "prepare", os.Args[1], os.Args[2]}, env); err != nil {
		fail(fmt.Errorf("exec preparer: %w", err))
	}
}
