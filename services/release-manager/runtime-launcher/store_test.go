//go:build android || linux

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

func fixture(t *testing.T) (string, string) {
	t.Helper()
	root := t.TempDir()
	os.Chmod(root, 0755)
	id := strings.Repeat("a", 32)
	slot := filepath.Join(root, "samba/releases", id)
	files := map[string]string{}
	for _, relative := range []string{"run", "bin/smbd", "lib/samba/vfs/fixture.so", "libexec/samba/samba-dcerpcd"} {
		target := filepath.Join(slot, relative)
		os.MkdirAll(filepath.Dir(target), 0755)
		content := []byte(relative)
		os.WriteFile(target, content, 0644)
		sum := sha256.Sum256(content)
		files[relative] = hex.EncodeToString(sum[:])
	}
	manifest := releaseManifest{ID: id, Service: "samba", Binary: "bin/smbd", Files: files, Prepared: true}
	raw, _ := json.Marshal(manifest)
	os.WriteFile(filepath.Join(slot, "manifest.json"), raw, 0644)
	if err := os.Symlink(filepath.Join("releases", id), filepath.Join(root, "samba/current")); err != nil {
		t.Fatal(err)
	}
	return root, slot
}

func TestVerifiedSlotAcceptsOnlyCompleteProtectedSamba(t *testing.T) {
	root, slot := fixture(t)
	got, _, err := verifiedSambaSlot(root, uint32(os.Getuid()))
	if err != nil || got != slot {
		t.Fatalf("%s %v", got, err)
	}
	if _, _, err := verifiedSambaSlot(root, uint32(os.Getuid()+1)); err == nil {
		t.Fatal("untrusted owner accepted")
	}
	os.WriteFile(filepath.Join(slot, "lib/samba/vfs/fixture.so"), []byte("damaged"), 0644)
	if _, _, err := verifiedSambaSlot(root, uint32(os.Getuid())); err == nil {
		t.Fatal("corrupt module accepted")
	}
}

func TestSlotRejectsLinksExtraFilesAndWritableDirectories(t *testing.T) {
	for _, mode := range []string{"link", "extra", "permissions", "pointer"} {
		t.Run(mode, func(t *testing.T) {
			root, slot := fixture(t)
			switch mode {
			case "link":
				os.Remove(filepath.Join(slot, "bin/smbd"))
				os.Symlink(filepath.Join(slot, "run"), filepath.Join(slot, "bin/smbd"))
			case "extra":
				os.WriteFile(filepath.Join(slot, "unlisted"), []byte("extra"), 0644)
			case "permissions":
				os.Chmod(filepath.Join(slot, "lib/samba"), 0777)
			case "pointer":
				os.Remove(filepath.Join(root, "samba/current"))
				os.Symlink(slot, filepath.Join(root, "samba/current"))
			}
			if _, _, err := verifiedSambaSlot(root, uint32(os.Getuid())); err == nil {
				t.Fatal("unsafe slot accepted")
			}
		})
	}
}

func TestOnlyFixedSambaArgumentsAreAccepted(t *testing.T) {
	if _, check, err := sambaArgs([]string{"--check"}); err != nil || !check {
		t.Fatal(err)
	}
	if args, check, err := sambaArgs([]string{"--status"}); err != nil || check || len(args) != 3 || args[0] != "--locks" || args[1] != "--numeric" || args[2] != "--configfile=/data/adb/router-samba/smb.conf" {
		t.Fatalf("unfixed status arguments: %v %v", args, err)
	}
	valid, check, err := sambaArgs(nil)
	if err != nil || check || len(valid) != 4 {
		t.Fatal(err)
	}
	if _, _, err = sambaArgs(valid); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"--configfile=/tmp/untrusted"}, {"kms"}, {"--status", "--configfile=/tmp/untrusted"}, {"--foreground", "--foreground", "--debug-stdout", "--configfile=/data/adb/router-samba/smb.conf"}} {
		if _, _, err := sambaArgs(args); err == nil {
			t.Fatal("unsafe arguments accepted")
		}
	}
}
