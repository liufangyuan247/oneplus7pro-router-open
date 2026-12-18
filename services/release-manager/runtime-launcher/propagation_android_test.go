//go:build android

package main

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"syscall"
	"testing"
	"time"
)

// Every fixture mount is created only after entering an outer private mount
// namespace. The real Android host mount tree and physical USB are untouched.
func TestRuntimeSlavePropagationFixture(t *testing.T) {
	switch os.Getenv("ROUTER_MOUNT_FIXTURE_MODE") {
	case "outer":
		if err := outerPropagationFixture(os.Getenv("ROUTER_MOUNT_FIXTURE_ROOT")); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		os.Exit(0)
	case "inner":
		if err := innerPropagationFixture(os.Getenv("ROUTER_MOUNT_FIXTURE_ROOT")); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	if os.Geteuid() != 0 {
		t.Skip("mount propagation fixture requires root in its isolated namespace")
	}
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	root := t.TempDir()
	before, err := os.ReadFile(threadProcFile("mountinfo"))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	command := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestRuntimeSlavePropagationFixture$")
	command.Env = append(os.Environ(), "ROUTER_MOUNT_FIXTURE_MODE=outer", "ROUTER_MOUNT_FIXTURE_ROOT="+root)
	output, err := command.CombinedOutput()
	if err != nil {
		t.Fatalf("isolated propagation fixture: %v: %s", err, output)
	}
	after, err := os.ReadFile(threadProcFile("mountinfo"))
	if err != nil {
		t.Fatal(err)
	}
	// Only this process's namespace is compared; no fixture mount may escape.
	if string(before) != string(after) {
		t.Fatal("fixture changed the test parent's mount table")
	}
}

func TestNamespaceEvidenceTracksNonleaderLockedThread(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("thread namespace fixture requires root")
	}
	type evidence struct {
		tid int
		run chan bool
	}
	type result struct {
		before, after, leaderBefore, leaderAfter, procPath string
		err                                                error
	}
	ready := make(chan evidence, 2)
	results := make(chan result, 1)
	worker := func() {
		runtime.LockOSThread()
		run := make(chan bool)
		ready <- evidence{syscall.Gettid(), run}
		if !<-run {
			runtime.UnlockOSThread()
			return
		}
		// Do not unlock a thread after changing its namespace. Exiting this
		// locked goroutine makes Go retire the thread instead of reusing it.
		value := result{procPath: threadProcFile("ns/mnt")}
		value.before, value.err = os.Readlink(value.procPath)
		if value.err != nil {
			results <- value
			return
		}
		value.leaderBefore, value.err = os.Readlink("/proc/self/ns/mnt")
		if value.err != nil {
			results <- value
			return
		}
		if value.err = isolateRuntimeNamespace(); value.err != nil {
			results <- value
			return
		}
		value.after, value.err = os.Readlink(threadProcFile("ns/mnt"))
		if value.err != nil {
			results <- value
			return
		}
		value.leaderAfter, value.err = os.Readlink("/proc/self/ns/mnt")
		results <- value
	}
	go worker()
	go worker()
	first, second := <-ready, <-ready
	selected, other := first, second
	if selected.tid == os.Getpid() {
		selected, other = other, selected
	}
	if selected.tid == os.Getpid() || first.tid == second.tid {
		t.Fatal("fixture did not create separate OS threads")
	}
	other.run <- false
	selected.run <- true
	value := <-results
	if value.err != nil {
		t.Fatal(value.err)
	}
	want := filepath.Join("/proc/self/task", fmt.Sprint(selected.tid), "ns/mnt")
	if value.procPath != want {
		t.Fatalf("namespace evidence read wrong thread: %s", value.procPath)
	}
	if value.before == value.after {
		t.Fatal("locked worker namespace did not change")
	}
	if value.leaderBefore != value.leaderAfter {
		t.Fatal("worker altered the thread-group leader namespace")
	}
	if value.after == value.leaderAfter {
		t.Fatal("namespace check still observes thread-group leader")
	}
}

func fixtureWait(path string) error {
	for i := 0; i < 200; i++ {
		if _, err := os.Stat(path); err == nil {
			return nil
		}
		time.Sleep(25 * time.Millisecond)
	}
	return fmt.Errorf("fixture handshake timed out: %s", filepath.Base(path))
}

func outerPropagationFixture(root string) error {
	runtime.LockOSThread()
	if err := syscall.Unshare(syscall.CLONE_NEWNS); err != nil {
		return err
	}
	if err := syscall.Mount("", "/", "", syscall.MS_REC|syscall.MS_PRIVATE, ""); err != nil {
		return err
	}
	host := filepath.Join(root, "simulated-host")
	if err := os.Mkdir(host, 0700); err != nil {
		return err
	}
	if err := syscall.Mount("tmpfs", host, "tmpfs", syscall.MS_NODEV|syscall.MS_NOSUID, "size=1m"); err != nil {
		return err
	}
	defer syscall.Unmount(host, syscall.MNT_DETACH)
	if err := syscall.Mount("", host, "", syscall.MS_SHARED, ""); err != nil {
		return err
	}
	for _, name := range []string{"incoming", "outgoing"} {
		if err := os.Mkdir(filepath.Join(host, name), 0700); err != nil {
			return err
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	command := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestRuntimeSlavePropagationFixture$")
	command.Env = append(os.Environ(), "ROUTER_MOUNT_FIXTURE_MODE=inner", "ROUTER_MOUNT_FIXTURE_ROOT="+root)
	command.Stdout = os.Stdout
	command.Stderr = os.Stderr
	if err := command.Start(); err != nil {
		return err
	}
	defer func() {
		if command.ProcessState == nil {
			command.Process.Kill()
			command.Wait()
		}
	}()
	if err := fixtureWait(filepath.Join(root, "inner-ready")); err != nil {
		return err
	}
	incoming := filepath.Join(host, "incoming")
	if err := syscall.Mount("tmpfs", incoming, "tmpfs", syscall.MS_NODEV|syscall.MS_NOSUID, "size=1m"); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(incoming, "inbound-marker"), []byte("inbound"), 0600); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(root, "outer-ready"), nil, 0600); err != nil {
		return err
	}
	if err := command.Wait(); err != nil {
		return err
	}
	if _, err := os.Stat(filepath.Join(host, "outgoing/outbound-marker")); !os.IsNotExist(err) {
		return fmt.Errorf("child mount propagated back to simulated host")
	}
	if err := fixtureWait(filepath.Join(root, "inner-verified-inbound")); err != nil {
		return err
	}
	return nil
}

func innerPropagationFixture(root string) error {
	if err := isolateRuntimeNamespace(); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(root, "inner-ready"), nil, 0600); err != nil {
		return err
	}
	if err := fixtureWait(filepath.Join(root, "outer-ready")); err != nil {
		return err
	}
	host := filepath.Join(root, "simulated-host")
	if err := fixtureWait(filepath.Join(host, "incoming/inbound-marker")); err != nil {
		return fmt.Errorf("inbound mount did not propagate: %w", err)
	}
	outgoing := filepath.Join(host, "outgoing")
	if err := syscall.Mount("tmpfs", outgoing, "tmpfs", syscall.MS_NODEV|syscall.MS_NOSUID, "size=1m"); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(outgoing, "outbound-marker"), []byte("outbound"), 0600); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(root, "inner-verified-inbound"), nil, 0600); err != nil {
		return err
	}
	return nil
}
