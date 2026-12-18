//go:build android || linux

package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
)

var releaseID = regexp.MustCompile(`^[a-f0-9]{32}$`)

type releaseManifest struct {
	ID       string            `json:"id"`
	Service  string            `json:"service"`
	Binary   string            `json:"binary"`
	Files    map[string]string `json:"files"`
	Prepared bool              `json:"preparedWithReadOnlyBase"`
}

func guardedInfo(path string, owner uint32, directory bool) (os.FileInfo, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if info.Mode()&os.ModeSymlink != 0 || info.IsDir() != directory || (!directory && !info.Mode().IsRegular()) {
		return nil, fmt.Errorf("nonregular runtime member: %s", filepath.Base(path))
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || stat.Uid != owner || info.Mode().Perm()&0022 != 0 {
		return nil, fmt.Errorf("runtime ownership or write permissions are unsafe")
	}
	return info, nil
}

func verifiedSambaSlot(root string, owner uint32) (string, releaseManifest, error) {
	var manifest releaseManifest
	if _, err := guardedInfo(root, owner, true); err != nil {
		return "", manifest, err
	}
	service := filepath.Join(root, "samba")
	if _, err := guardedInfo(service, owner, true); err != nil {
		return "", manifest, err
	}
	link := filepath.Join(service, "current")
	info, err := os.Lstat(link)
	if err != nil {
		return "", manifest, err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || stat.Uid != owner || info.Mode()&os.ModeSymlink == 0 {
		return "", manifest, fmt.Errorf("runtime pointer must be a protected link")
	}
	relative, err := os.Readlink(link)
	if err != nil {
		return "", manifest, err
	}
	id := filepath.Base(relative)
	if !releaseID.MatchString(id) || relative != filepath.Join("releases", id) {
		return "", manifest, fmt.Errorf("invalid runtime pointer")
	}
	releases := filepath.Join(service, "releases")
	if _, err := guardedInfo(releases, owner, true); err != nil {
		return "", manifest, err
	}
	slot := filepath.Join(releases, id)
	if _, err := guardedInfo(slot, owner, true); err != nil {
		return "", manifest, err
	}
	if _, err := guardedInfo(filepath.Join(slot, "manifest.json"), owner, false); err != nil {
		return "", manifest, err
	}
	raw, err := os.ReadFile(filepath.Join(slot, "manifest.json"))
	if err != nil {
		return "", manifest, err
	}
	if err = json.Unmarshal(raw, &manifest); err != nil {
		return "", manifest, err
	}
	if manifest.ID != id || manifest.Service != "samba" || manifest.Binary != "bin/smbd" || !manifest.Prepared || len(manifest.Files) == 0 {
		return "", manifest, fmt.Errorf("runtime identity does not match Samba")
	}
	if manifest.Files["bin/smbd"] == "" || manifest.Files["run"] == "" {
		return "", manifest, fmt.Errorf("runtime executable is missing")
	}
	modules, rpc := false, false
	for relative, expected := range manifest.Files {
		if !filepath.IsLocal(relative) || relative == "." || filepath.ToSlash(relative) != relative {
			return "", manifest, fmt.Errorf("nonlocal runtime member")
		}
		decoded, err := hex.DecodeString(expected)
		if err != nil || len(decoded) != sha256.Size {
			return "", manifest, fmt.Errorf("invalid runtime checksum")
		}
		path := filepath.Join(slot, relative)
		for current := filepath.Dir(path); current != slot; current = filepath.Dir(current) {
			if _, err := guardedInfo(current, owner, true); err != nil {
				return "", manifest, err
			}
		}
		if _, err := guardedInfo(path, owner, false); err != nil {
			return "", manifest, err
		}
		file, err := os.Open(path)
		if err != nil {
			return "", manifest, err
		}
		hash := sha256.New()
		_, copyErr := io.Copy(hash, file)
		file.Close()
		if copyErr != nil {
			return "", manifest, copyErr
		}
		if hex.EncodeToString(hash.Sum(nil)) != expected {
			return "", manifest, fmt.Errorf("runtime checksum mismatch: %s", relative)
		}
		modules = modules || strings.HasPrefix(relative, "lib/samba/")
		rpc = rpc || strings.HasPrefix(relative, "libexec/samba/")
	}
	if !modules || !rpc {
		return "", manifest, fmt.Errorf("Samba modules and RPC helpers must be sealed")
	}
	err = filepath.WalkDir(slot, func(path string, entry os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if entry.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("runtime links are forbidden")
		}
		if entry.IsDir() {
			_, err := guardedInfo(path, owner, true)
			return err
		}
		relative, err := filepath.Rel(slot, path)
		if err != nil {
			return err
		}
		if relative == "manifest.json" || relative == "verification.sha256" {
			_, err := guardedInfo(path, owner, false)
			return err
		}
		if manifest.Files[filepath.ToSlash(relative)] == "" {
			return fmt.Errorf("unlisted runtime file")
		}
		return nil
	})
	return slot, manifest, err
}

func sambaArgs(args []string) ([]string, bool, error) {
	if len(args) == 1 && args[0] == "--check" {
		return nil, true, nil
	}
	if len(args) == 1 && args[0] == "--status" {
		return []string{"--locks", "--numeric", "--configfile=/data/adb/router-samba/smb.conf"}, false, nil
	}
	expected := []string{"--foreground", "--no-process-group", "--debug-stdout", "--configfile=/data/adb/router-samba/smb.conf"}
	if len(args) == 0 {
		return expected, false, nil
	}
	if len(args) != len(expected) {
		return nil, false, fmt.Errorf("fixed Samba startup arguments required")
	}
	seen := map[string]bool{}
	for _, argument := range args {
		allowed := false
		for _, value := range expected {
			allowed = allowed || argument == value
		}
		if !allowed || seen[argument] {
			return nil, false, fmt.Errorf("unsupported Samba startup argument")
		}
		seen[argument] = true
	}
	return args, false, nil
}
