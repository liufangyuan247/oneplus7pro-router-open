//go:build android

// Samba keeps privileged file access, but its compiled absolute library/module
// and RPC helper paths are resolved within a private read-only mount namespace.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	store  = "/data/local/router-releases"
	prefix = "/data/data/com.termux/files/usr"
	home   = "/data/data/com.termux/files/home"
)

func fail(err error) { fmt.Fprintln(os.Stderr, err); os.Exit(1) }

func bindReadOnly(source, target string, directory bool) error {
	original, err := os.Lstat(target)
	if err != nil {
		return err
	}
	if original.Mode()&os.ModeSymlink != 0 || original.IsDir() != directory {
		return fmt.Errorf("unexpected runtime mount target")
	}
	if err = syscall.Mount(source, target, "", syscall.MS_BIND, ""); err != nil {
		return err
	}
	// These overlays are immutable release contents. Only their own propagation
	// is made private; shared USB/storage subtrees retain inbound propagation.
	privateFlags := uintptr(syscall.MS_PRIVATE)
	if directory {
		privateFlags |= syscall.MS_REC
	}
	if err = syscall.Mount("", target, "", privateFlags, ""); err != nil {
		return err
	}
	return syscall.Mount("", target, "", syscall.MS_BIND|syscall.MS_REMOUNT|syscall.MS_RDONLY|syscall.MS_NODEV|syscall.MS_NOSUID, "")
}

func isolateRuntimeNamespace() error {
	runtime.LockOSThread()
	if err := syscall.Unshare(syscall.CLONE_NEWNS); err != nil {
		return fmt.Errorf("private runtime namespace: %w", err)
	}
	if err := syscall.Mount("", "/", "", syscall.MS_REC|syscall.MS_SLAVE, ""); err != nil {
		return fmt.Errorf("one-way inbound propagation: %w", err)
	}
	return nil
}

func privateRuntime(slot string) error {
	if err := isolateRuntimeNamespace(); err != nil {
		return err
	}
	// Binding the complete private lib tree also covers MODULESDIR, lib-dynload,
	// optional Python imports and any unversioned dlopen name.
	if err := bindReadOnly(filepath.Join(slot, "lib"), prefix+"/lib", true); err != nil {
		return fmt.Errorf("private libraries: %w", err)
	}
	if err := bindReadOnly(filepath.Join(slot, "libexec/samba"), prefix+"/libexec/samba", true); err != nil {
		return fmt.Errorf("private RPC helpers: %w", err)
	}
	for _, name := range []string{"smbd", "nmbd", "smbstatus", "smbpasswd", "smbclient", "testparm"} {
		source := filepath.Join(slot, "bin", name)
		if _, err := os.Stat(source); os.IsNotExist(err) {
			continue
		} else if err != nil {
			return err
		}
		if err := bindReadOnly(source, prefix+"/bin/"+name, false); err != nil {
			return fmt.Errorf("private Samba helper %s: %w", name, err)
		}
	}
	return nil
}

// unshare(CLONE_NEWNS) changes the calling thread. /proc/self/ns and mountinfo
// describe the thread-group leader, which need not be the locked Go thread.
func threadProcFile(name string) string {
	return filepath.Join("/proc/self/task", strconv.Itoa(syscall.Gettid()), name)
}

func propagationInfo() map[string][]string {
	result := map[string][]string{}
	raw, err := os.ReadFile(threadProcFile("mountinfo"))
	if err != nil {
		return result
	}
	for _, line := range strings.Split(string(raw), "\n") {
		fields := strings.Fields(line)
		if len(fields) < 7 {
			continue
		}
		if fields[4] != "/" && fields[4] != "/mnt" && fields[4] != "/storage" && fields[4] != prefix+"/lib" && fields[4] != prefix+"/libexec/samba" {
			continue
		}
		tags := []string{}
		for _, value := range fields[6:] {
			if value == "-" {
				break
			}
			tags = append(tags, value)
		}
		result[fields[4]] = tags
	}
	return result
}

func runtimeEnv(slot string) []string {
	env := []string{"HOME=" + home, "PREFIX=" + prefix, "PATH=" + slot + "/bin:/system/bin:/system/xbin:/vendor/bin", "TMPDIR=" + prefix + "/tmp", "LANG=C.UTF-8", "TZ=Asia/Shanghai", "LD_LIBRARY_PATH=" + slot + "/lib:" + slot + "/lib/samba", "PYTHONHOME=" + slot, "PYTHONDONTWRITEBYTECODE=1"}
	for _, name := range []string{"ossl-modules-3", "ossl-modules"} {
		if info, err := os.Stat(filepath.Join(slot, name)); err == nil && info.IsDir() {
			env = append(env, "OPENSSL_MODULES="+filepath.Join(slot, name))
			break
		}
	}
	return env
}

func main() {
	if os.Geteuid() != 0 || len(os.Args) < 2 || os.Args[1] != "samba" {
		fail(fmt.Errorf("root and fixed Samba service required"))
	}
	runtime.LockOSThread()
	args, check, err := sambaArgs(os.Args[2:])
	if err != nil {
		fail(err)
	}
	slot, manifest, err := verifiedSambaSlot(store, 0)
	if err != nil {
		fail(err)
	}
	before, err := os.Readlink(threadProcFile("ns/mnt"))
	if err != nil {
		fail(err)
	}
	beforePropagation := propagationInfo()
	if err = privateRuntime(slot); err != nil {
		fail(err)
	}
	after, err := os.Readlink(threadProcFile("ns/mnt"))
	if err != nil {
		fail(err)
	}
	if before == after {
		fail(fmt.Errorf("runtime namespace was not isolated"))
	}
	env := runtimeEnv(slot)
	binary := filepath.Join(slot, "bin/smbd")
	status := len(os.Args) == 3 && os.Args[2] == "--status"
	if status {
		if manifest.Files["bin/smbstatus"] == "" {
			fail(fmt.Errorf("private status helper is missing"))
		}
		binary = filepath.Join(slot, "bin/smbstatus")
	}
	if check {
		var stat syscall.Statfs_t
		if err = syscall.Statfs(prefix+"/lib", &stat); err != nil {
			fail(err)
		}
		if stat.Flags&1 == 0 {
			fail(fmt.Errorf("runtime libraries are writable"))
		}
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, binary, "--configfile=/data/adb/router-samba/smb.conf", "--version")
		cmd.Env = env
		output, err := cmd.Output()
		if err != nil {
			fail(fmt.Errorf("private Samba loader probe failed: %w", err))
		}
		report := map[string]any{"service": "samba", "release": manifest.ID, "namespaceBefore": before, "namespaceAfter": after, "propagationBefore": beforePropagation, "propagationAfter": propagationInfo(), "librariesReadOnly": true, "versionProbe": string(output), "serviceStarted": false}
		if err = json.NewEncoder(os.Stdout).Encode(report); err != nil {
			fail(err)
		}
		return
	}
	if err = syscall.Exec(binary, append([]string{binary}, args...), env); err != nil {
		fail(fmt.Errorf("private Samba exec: %w", err))
	}
}
