package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"time"
)

var releaseID = regexp.MustCompile(`^[a-f0-9]{32}$`)

// Fixed allowlist: never discover services by walking user-controlled folders.
var recoverServices = []string{"rclone", "qbittorrent", "openlist", "mihomo", "cpa", "cpa-usage-keeper", "aria2", "caddy", "adguardhome", "router-admin", "samba", "browser-mcp", "pairdrop", "searxng", "studioos-updater"}

func allowedRecoveryService(name string) bool {
	for _, allowed := range recoverServices {
		if name == allowed {
			return true
		}
	}
	return false
}

type recoveryManifest struct {
	ID      string            `json:"id"`
	Service string            `json:"service"`
	Binary  string            `json:"binary"`
	Files   map[string]string `json:"files"`
	Version string            `json:"version,omitempty"`
}
type recoveryJournal struct {
	Old               string             `json:"old"`
	New               string             `json:"new"`
	Phase             string             `json:"phase"`
	Selected          string             `json:"selected,omitempty"`
	RecoveryStartedAt string             `json:"recoveryStartedAt,omitempty"`
	RecoveryDeadline  string             `json:"recoveryDeadline,omitempty"`
	ResumeRequested   bool               `json:"resumeRequested,omitempty"`
	LastProbeAt       string             `json:"lastProbeAt,omitempty"`
	Migration         *recoveryMigration `json:"migration,omitempty"`
	MigrationRollback bool               `json:"migrationRollback,omitempty"`
}

type recoveryLauncher struct {
	Target    string `json:"target"`
	Backup    string `json:"backup"`
	SHA256    string `json:"sha256"`
	NewSHA256 string `json:"newSha256"`
	UID       int    `json:"uid"`
	GID       int    `json:"gid"`
	Mode      uint32 `json:"mode"`
}
type recoveryMigration struct {
	SchemaVersion            int                `json:"schemaVersion"`
	ID                       string             `json:"id"`
	Service                  string             `json:"service"`
	Baseline                 string             `json:"baseline"`
	OriginalExecutable       string             `json:"originalExecutable"`
	OriginalExecutableSHA256 string             `json:"originalExecutableSha256"`
	Launchers                []recoveryLauncher `json:"launchers"`
}

// All callers use a fixed service allowlist. Runtime operations are injected so
// cold-start and interruption tests never signal a production service.
type recoveryRuntime interface {
	Available(name string) bool
	Matches(name, id string) error
	Stop(name string) error
	Resume(name string) error
	Ready(name, id string) error
}

type migrationRecoveryRuntime interface {
	RestoreMigration(name string, migration recoveryMigration) error
	MatchesOriginal(name string, migration recoveryMigration) error
	ReadyOriginal(name string, migration recoveryMigration) error
}

func sha256File(path string) (string, error) {
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	digest := sha256.New()
	if _, err = io.Copy(digest, file); err != nil {
		return "", err
	}
	return hex.EncodeToString(digest.Sum(nil)), nil
}

// Validate backup identity before any privileged write. Source and destination
// are fixed by service/target, never arbitrary paths supplied by an artifact.
func migrationBackup(root, name string, migration recoveryMigration) (recoveryLauncher, string, error) {
	var entry recoveryLauncher
	if !allowedRecoveryService(name) || migration.SchemaVersion != 1 || migration.Service != name || !releaseID.MatchString(migration.ID) || !releaseID.MatchString(migration.Baseline) || len(migration.Launchers) != 1 {
		return entry, "", fmt.Errorf("invalid migration recovery record")
	}
	entry = migration.Launchers[0]
	target := "run"
	if name == "samba" {
		target = "samba-helper"
	}
	want := filepath.ToSlash(filepath.Join("migration-backups", name, migration.ID, target+".original"))
	if entry.Target != target || entry.Backup != want || entry.Mode != 0700 || entry.UID < 0 || entry.GID < 0 {
		return entry, "", fmt.Errorf("invalid launcher recovery target")
	}
	path := filepath.Join(root, filepath.FromSlash(want))
	for current := path; current != root; current = filepath.Dir(current) {
		info, err := os.Lstat(current)
		if err != nil {
			return entry, "", err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return entry, "", fmt.Errorf("symbolic migration backup")
		}
		if current == path && !info.Mode().IsRegular() {
			return entry, "", fmt.Errorf("nonregular migration backup")
		}
	}
	actual, err := sha256File(path)
	if err != nil {
		return entry, "", err
	}
	if actual != entry.SHA256 {
		return entry, "", fmt.Errorf("migration launcher checksum mismatch")
	}
	return entry, path, nil
}

func validSlot(root, name, id string) error {
	if !releaseID.MatchString(id) {
		return fmt.Errorf("invalid release ID")
	}
	slot := filepath.Join(root, name, "releases", id)
	info, err := os.Lstat(slot)
	if err != nil || !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("missing or symbolic release")
	}
	mi, err := os.Lstat(filepath.Join(slot, "manifest.json"))
	if err != nil || !mi.Mode().IsRegular() {
		return fmt.Errorf("invalid release manifest")
	}
	raw, err := os.ReadFile(filepath.Join(slot, "manifest.json"))
	if err != nil {
		return err
	}
	var manifest recoveryManifest
	if err = json.Unmarshal(raw, &manifest); err != nil {
		return err
	}
	if manifest.ID != id || manifest.Service != name || len(manifest.Files) == 0 {
		return fmt.Errorf("release identity mismatch")
	}
	if manifest.Files["run"] == "" || manifest.Files[manifest.Binary] == "" {
		return fmt.Errorf("missing release entrypoint")
	}
	if err := filepath.WalkDir(slot, func(path string, entry os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("symbolic release member")
		}
		if entry.IsDir() {
			return nil
		}
		relative, err := filepath.Rel(slot, path)
		if err != nil {
			return err
		}
		if relative != "manifest.json" && relative != "verification.sha256" && manifest.Files[filepath.ToSlash(relative)] == "" {
			return fmt.Errorf("unlisted release member")
		}
		return nil
	}); err != nil {
		return err
	}
	for relative, expected := range manifest.Files {
		if !filepath.IsLocal(relative) || relative == "." {
			return fmt.Errorf("nonlocal release file")
		}
		path := filepath.Join(slot, relative)
		for ancestor := path; ancestor != slot; ancestor = filepath.Dir(ancestor) {
			stat, err := os.Lstat(ancestor)
			if err != nil {
				return err
			}
			if stat.Mode()&os.ModeSymlink != 0 {
				return fmt.Errorf("symbolic release member")
			}
			if ancestor == path && !stat.Mode().IsRegular() {
				return fmt.Errorf("nonregular release member")
			}
		}
		file, err := os.Open(path)
		if err != nil {
			return err
		}
		hash := sha256.New()
		_, err = io.Copy(hash, file)
		file.Close()
		if err != nil {
			return err
		}
		if hex.EncodeToString(hash.Sum(nil)) != expected {
			return fmt.Errorf("release checksum mismatch")
		}
	}
	return nil
}

func atomicRecoveryJSON(path string, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	tmp := path + ".recovery-new"
	file, err := os.OpenFile(tmp, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	if err = file.Chmod(0644); err != nil {
		file.Close()
		return err
	}
	if _, err = file.Write(raw); err == nil {
		err = file.Sync()
	}
	file.Close()
	if err != nil {
		return err
	}
	if err = os.Rename(tmp, path); err != nil {
		return err
	}
	dir, err := os.Open(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func recoveryTask(base string, changes map[string]any) error {
	data := map[string]any{}
	if raw, err := os.ReadFile(filepath.Join(base, "task.json")); err == nil {
		_ = json.Unmarshal(raw, &data)
	}
	if data == nil {
		data = map[string]any{}
	}
	for key, value := range changes {
		data[key] = value
	}
	data["updatedAt"] = time.Now().UTC().Format(time.RFC3339Nano)
	if data["running"] == false {
		data["finishedAt"] = data["updatedAt"]
	}
	return atomicRecoveryJSON(filepath.Join(base, "task.json"), data)
}

func readRecoveryJournal(path string) (recoveryJournal, error) {
	var journal recoveryJournal
	raw, err := os.ReadFile(path)
	if err == nil {
		err = json.Unmarshal(raw, &journal)
	}
	return journal, err
}

func selectedRecoverySlot(root, name string, journal recoveryJournal) (string, error) {
	selected := journal.Old
	if journal.Phase == "committed" {
		selected = journal.New
	}
	if journal.Phase == "recovery-verifying" || journal.Phase == "recovery-failed" || journal.Phase == "recovery-ready" {
		selected = journal.Selected
	}
	if err := validSlot(root, name, selected); err != nil {
		if selected != journal.Old && validSlot(root, name, journal.Old) == nil {
			return journal.Old, nil
		}
		return "", err
	}
	return selected, nil
}

func isolateRecoveryService(root, services, name, message string) error {
	marker := filepath.Join(services, name, "down")
	if info, err := os.Lstat(marker); err == nil {
		if !info.Mode().IsRegular() {
			return fmt.Errorf("unsafe service state marker")
		}
	} else if os.IsNotExist(err) {
		file, err := os.OpenFile(marker, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		file.Close()
	} else {
		return err
	}
	return recoveryTask(filepath.Join(root, name), map[string]any{"phase": "FAILED", "running": false, "ok": false, "message": message})
}

func recoverServiceRecord(root, services, name string) error {
	base := filepath.Join(root, name)
	journalPath := filepath.Join(base, "pending.json")
	journal, err := readRecoveryJournal(journalPath)
	if os.IsNotExist(err) {
		raw, _ := os.ReadFile(filepath.Join(base, "task.json"))
		var task map[string]any
		if json.Unmarshal(raw, &task) == nil && ((task["phase"] == "RECOVERED" && task["ok"] != true) || task["phase"] == "RECOVERING") {
			link, e := os.Readlink(filepath.Join(base, "current"))
			id := filepath.Base(link)
			if e != nil || filepath.Clean(link) != filepath.Join("releases", id) || validSlot(root, name, id) != nil {
				return recoveryTask(base, map[string]any{"phase": "FAILED", "running": false, "ok": false, "message": "旧恢复结果缺少可验证的当前版本，请检查救援副本"})
			}
			started := time.Now().UTC()
			journal = recoveryJournal{Old: id, New: id, Selected: id, Phase: "recovery-verifying", RecoveryStartedAt: started.Format(time.RFC3339Nano), RecoveryDeadline: started.Add(3 * time.Minute).Format(time.RFC3339Nano)}
			if e := atomicRecoveryJSON(journalPath, journal); e != nil {
				return e
			}
			return recoveryTask(base, map[string]any{"phase": "RECOVERING", "running": true, "ok": false, "error": "", "finishedAt": "", "message": "正在补验此前恢复版本的实际进程和接口"})
		}
		if task != nil && task["running"] == true {
			return recoveryTask(base, map[string]any{"phase": "FAILED", "running": false, "ok": false, "message": "准备任务被中断，当前版本未切换"})
		}
		return nil
	}
	if err != nil {
		return isolateRecoveryService(root, services, name, "发布记录损坏，已隔离此服务，其他服务继续启动")
	}
	// A verification round never rewrites the pointer, restarts an initializing
	// service, or turns a failed task back into an apparently running job.
	if journal.Phase == "recovery-verifying" || journal.Phase == "recovery-failed" {
		return nil
	}
	if journal.Phase == "recovery-ready" {
		journal.Phase = "recovery-verifying"
		journal.RecoveryDeadline = time.Now().UTC().Add(3 * time.Minute).Format(time.RFC3339Nano)
		return atomicRecoveryJSON(journalPath, journal)
	}
	if journal.Migration != nil && journal.Phase != "committed" && !journal.MigrationRollback {
		return fmt.Errorf("migration launchers have not been restored")
	}
	selected, err := selectedRecoverySlot(root, name, journal)
	if err != nil {
		return isolateRecoveryService(root, services, name, "发布恢复失败，已隔离此服务，其他服务继续启动")
	}
	tmp := filepath.Join(base, ".boot-current-new")
	_ = os.Remove(tmp)
	if err := os.Symlink(filepath.Join("releases", selected), tmp); err != nil {
		return err
	}
	if err := os.Rename(tmp, filepath.Join(base, "current")); err != nil {
		return err
	}
	started := time.Now().UTC()
	journal.Phase = "recovery-verifying"
	journal.Selected = selected
	journal.RecoveryStartedAt = started.Format(time.RFC3339Nano)
	journal.RecoveryDeadline = started.Add(3 * time.Minute).Format(time.RFC3339Nano)
	journal.ResumeRequested = false
	journal.LastProbeAt = ""
	// pending stays durable until the actual process AND endpoint have passed.
	// This also blocks new deployments and keeps healthd out of the transaction.
	if err := atomicRecoveryJSON(journalPath, journal); err != nil {
		return err
	}
	if journal.MigrationRollback {
		if err := atomicRecoveryJSON(filepath.Join(base, "migration-state.json"), map[string]any{"isolated": false, "migrationRolledBack": true, "baseline": selected, "migrationId": journal.Migration.ID}); err != nil {
			return err
		}
	}
	if err := recoveryTask(base, map[string]any{"phase": "RECOVERING", "running": true, "ok": false, "error": "", "finishedAt": "", "message": "已恢复版本指针，等待实际进程和接口就绪验证"}); err != nil {
		return err
	}
	fmt.Printf("release recovery: %s selected %s; readiness pending\n", name, selected)
	return nil
}

func recoverAll(root, services string) error {
	var failures []error
	for _, name := range recoverServices {
		if err := recoverServiceRecord(root, services, name); err != nil {
			failures = append(failures, fmt.Errorf("%s: %w", name, err))
		}
	}
	return errors.Join(failures...)
}

func failRecoveryVerification(root, name string, journal recoveryJournal, message string) error {
	journal.Phase = "recovery-failed"
	if err := atomicRecoveryJSON(filepath.Join(root, name, "pending.json"), journal); err != nil {
		return err
	}
	return recoveryTask(filepath.Join(root, name), map[string]any{"phase": "FAILED", "running": false, "ok": false, "message": message, "error": "恢复记录已保留，禁止未经验证继续发布"})
}

func verifyRecoveryChecks(root, services string, runtime recoveryRuntime) error {
	type waiting struct {
		name    string
		journal recoveryJournal
	}
	var pending []waiting
	for _, name := range recoverServices {
		journal, err := readRecoveryJournal(filepath.Join(root, name, "pending.json"))
		if err == nil && journal.Phase == "recovery-verifying" {
			pending = append(pending, waiting{name, journal})
		}
	}
	// Oldest unchecked service first avoids starvation when several apps return
	// slowly. One pass has a small budget; the keeper resumes it next round.
	sort.SliceStable(pending, func(i, j int) bool { return pending[i].journal.LastProbeAt < pending[j].journal.LastProbeAt })
	started := time.Now()
	var failures []error
	for _, item := range pending {
		if time.Since(started) > 8*time.Second {
			break
		}
		name, journal := item.name, item.journal
		base := filepath.Join(root, name)
		if journal.MigrationRollback && (journal.Migration == nil || journal.Migration.Baseline != journal.Selected) {
			if e := failRecoveryVerification(root, name, journal, "首次迁移恢复记录不完整，已停止自动操作"); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		deadline, err := time.Parse(time.RFC3339Nano, journal.RecoveryDeadline)
		if err != nil || time.Now().After(deadline) {
			if e := failRecoveryVerification(root, name, journal, "恢复版本未在期限内就绪，请检查此服务日志；其他服务继续运行"); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		link, err := os.Readlink(filepath.Join(base, "current"))
		if err != nil || filepath.Clean(link) != filepath.Join("releases", journal.Selected) || !releaseID.MatchString(journal.Selected) {
			if e := failRecoveryVerification(root, name, journal, "恢复版本指针发生变化，已停止自动操作"); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		if _, err := os.Stat(filepath.Join(services, name, "down")); err == nil {
			if e := failRecoveryVerification(root, name, journal, "服务保持停用状态，未自动改变启用设置"); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		journal.LastProbeAt = time.Now().UTC().Format(time.RFC3339Nano)
		if !runtime.Available(name) {
			if e := atomicRecoveryJSON(filepath.Join(base, "pending.json"), journal); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		if !journal.ResumeRequested {
			matches := runtime.Matches(name, journal.Selected)
			if journal.MigrationRollback {
				original, ok := runtime.(migrationRecoveryRuntime)
				if !ok {
					failures = append(failures, fmt.Errorf("migration recovery runtime unavailable"))
					continue
				}
				matches = original.MatchesOriginal(name, *journal.Migration)
			}
			if matches != nil {
				if err := runtime.Resume(name); err != nil {
					failures = append(failures, fmt.Errorf("%s resume: %w", name, err))
					continue
				}
			}
			journal.ResumeRequested = true
		}
		if e := atomicRecoveryJSON(filepath.Join(base, "pending.json"), journal); e != nil {
			failures = append(failures, e)
			continue
		}
		ready := runtime.Ready(name, journal.Selected)
		if journal.MigrationRollback {
			original, ok := runtime.(migrationRecoveryRuntime)
			if !ok {
				failures = append(failures, fmt.Errorf("migration recovery runtime unavailable"))
				continue
			}
			ready = original.ReadyOriginal(name, *journal.Migration)
		}
		if ready != nil {
			continue
		}
		if err := validSlot(root, name, journal.Selected); err != nil {
			if e := failRecoveryVerification(root, name, journal, "恢复版本完整性校验失败，请使用已验证的救援副本"); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		// Checkpoint before task.json/archive. If power is lost during either
		// write, the next round recognizes this identity and rechecks it.
		journal.Phase = "recovery-ready"
		if e := atomicRecoveryJSON(filepath.Join(base, "pending.json"), journal); e != nil {
			failures = append(failures, e)
			continue
		}
		result := map[string]any{"phase": "RECOVERED", "running": false, "ok": true, "error": "", "message": "恢复版本的文件、实际进程及接口均已验证"}
		if journal.MigrationRollback {
			result = map[string]any{"phase": "ROLLED_BACK", "running": false, "ok": false, "serviceReady": true, "migrationRolledBack": true, "isolated": false, "error": "首次迁移尚未完成", "message": "首次迁移中断，已恢复原启动脚本和原版本；服务就绪，请重新完成迁移"}
		} else if journal.Migration != nil {
			if e := atomicRecoveryJSON(filepath.Join(base, "migration-state.json"), map[string]any{"isolated": true, "migrationRolledBack": false, "baseline": journal.Selected, "migrationId": journal.Migration.ID}); e != nil {
				failures = append(failures, e)
				continue
			}
		}
		if e := recoveryTask(base, result); e != nil {
			failures = append(failures, e)
			continue
		}
		if e := os.Rename(filepath.Join(base, "pending.json"), filepath.Join(base, "recovered-journal.json")); e != nil {
			failures = append(failures, e)
			continue
		}
		if dir, e := os.Open(base); e == nil {
			e = dir.Sync()
			dir.Close()
			if e != nil {
				failures = append(failures, e)
			}
		} else {
			failures = append(failures, e)
		}
	}
	return errors.Join(failures...)
}

func recoverAndVerify(root, services string, runtime recoveryRuntime, live bool) error {
	var failures []error
	for _, name := range recoverServices {
		journal, err := readRecoveryJournal(filepath.Join(root, name, "pending.json"))
		if os.IsNotExist(err) {
			if e := recoverServiceRecord(root, services, name); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		if err == nil && (journal.Phase == "recovery-verifying" || journal.Phase == "recovery-failed") {
			continue
		}
		if err == nil && journal.Phase == "recovery-ready" {
			// A durable success checkpoint interrupted before its final archive
			// must be validated again, not restored to the original old pointer.
			journal.Phase = "recovery-verifying"
			journal.RecoveryDeadline = time.Now().UTC().Add(3 * time.Minute).Format(time.RFC3339Nano)
			if e := atomicRecoveryJSON(filepath.Join(root, name, "pending.json"), journal); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		if err == nil && journal.Migration != nil && journal.Phase != "committed" {
			original, ok := runtime.(migrationRecoveryRuntime)
			if !ok {
				failures = append(failures, fmt.Errorf("%s migration recovery unavailable", name))
				continue
			}
			if e := original.RestoreMigration(name, *journal.Migration); e != nil {
				_ = recoveryTask(filepath.Join(root, name), map[string]any{"phase": "FAILED", "running": false, "ok": false, "message": "首次迁移恢复校验失败，已保留备份和记录，请检查部署组件"})
				failures = append(failures, fmt.Errorf("%s migration: %w", name, e))
				continue
			}
			journal.MigrationRollback = true
			if runtime.Available(name) && original.MatchesOriginal(name, *journal.Migration) != nil {
				if e := runtime.Stop(name); e != nil {
					failures = append(failures, fmt.Errorf("%s stop: %w", name, e))
					continue
				}
			}
			if e := atomicRecoveryJSON(filepath.Join(root, name, "pending.json"), journal); e != nil {
				failures = append(failures, e)
				continue
			}
			if e := recoverServiceRecord(root, services, name); e != nil {
				failures = append(failures, e)
			}
			continue
		}
		selected, selectionError := selectedRecoverySlot(root, name, journal)
		if runtime.Available(name) && (err != nil || selectionError != nil || runtime.Matches(name, selected) != nil) {
			if e := runtime.Stop(name); e != nil {
				failures = append(failures, fmt.Errorf("%s stop: %w", name, e))
				continue
			}
		}
		if e := recoverServiceRecord(root, services, name); e != nil {
			failures = append(failures, fmt.Errorf("%s: %w", name, e))
		}
	}
	if live {
		if err := verifyRecoveryChecks(root, services, runtime); err != nil {
			failures = append(failures, err)
		}
	}
	return errors.Join(failures...)
}
