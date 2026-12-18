//go:build android

package main

import (
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

func openRunitControl(services, name string) (*os.File, error) {
	if !allowedRecoveryService(name) {
		return nil, fmt.Errorf("unsupported service")
	}
	path := filepath.Join(services, name, "supervise/control")
	anchor := filepath.Dir(filepath.Dir(services))
	for current := path; current != filepath.Dir(anchor); current = filepath.Dir(current) {
		info, err := os.Lstat(current)
		if err != nil {
			return nil, err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("symbolic service supervision path")
		}
		if current == path && info.Mode()&os.ModeNamedPipe == 0 {
			return nil, fmt.Errorf("service control is not a FIFO")
		}
	}
	file, err := os.OpenFile(path, os.O_WRONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	if info, err := file.Stat(); err != nil || info.Mode()&os.ModeNamedPipe == 0 {
		file.Close()
		return nil, fmt.Errorf("service control is not a FIFO")
	}
	return file, nil
}

func runitControl(services, name, command string) error {
	file, err := openRunitControl(services, name)
	if err != nil {
		return fmt.Errorf("service supervisor is unavailable: %w", err)
	}
	defer file.Close()
	_, err = file.WriteString(command)
	return err
}

func cpaMigrationGuard(root string) (bool, string) {
	raw, err := os.ReadFile(filepath.Join(root, "cpa/pending.json"))
	if err == nil {
		var journal map[string]json.RawMessage
		if json.Unmarshal(raw, &journal) != nil {
			return true, "现有发布记录无法解析，已拒绝覆盖恢复上下文"
		}
		if value, ok := journal["migration"]; ok && string(value) != "null" {
			return true, "首次迁移仍有恢复记录，请等待原生迁移恢复完成后重新迁移"
		}
	} else if !os.IsNotExist(err) {
		return true, "现有发布记录无法读取，已拒绝覆盖恢复上下文"
	}
	raw, err = os.ReadFile(filepath.Join(root, "cpa/migration-state.json"))
	if err == nil {
		var state struct {
			Isolated *bool `json:"isolated"`
		}
		if json.Unmarshal(raw, &state) != nil {
			return true, "迁移状态无法解析，已拒绝覆盖恢复上下文"
		}
		if state.Isolated != nil && !*state.Isolated {
			return true, "CPA 已退回原启动脚本，首次迁移尚未完成；请重新完成迁移后再使用私有版本救援"
		}
	} else if !os.IsNotExist(err) {
		return true, "迁移状态无法读取，已拒绝覆盖恢复上下文"
	}
	return false, ""
}

func rescueCPA(root, services string, checkOnly bool) error {
	id, err := rescueSlot(root, "cpa")
	if err != nil {
		return err
	}
	if checkOnly {
		blocked, message := cpaMigrationGuard(root)
		return json.NewEncoder(os.Stdout).Encode(map[string]any{"service": "cpa", "verifiedRescue": true, "release": id, "rescueAllowed": !blocked, "migrationPending": blocked, "message": message})
	}
	lock, err := os.OpenFile(filepath.Join(root, "transaction.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err = syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return fmt.Errorf("a release task is still running; no changes made")
	}
	if blocked, message := cpaMigrationGuard(root); blocked {
		return fmt.Errorf("%s；救援副本未改动，现有 pending 记录已保留", message)
	}
	fmt.Println("CPA verified rescue slot:", id)
	// Re-verify under the lock. The journal's fallback is the verified rescue
	// itself, so a second power loss cannot select the broken active candidate.
	if err = validSlot(root, "cpa", id); err != nil {
		return err
	}
	journal := filepath.Join(root, "cpa/pending.json")
	if err = atomicRecoveryJSON(journal, recoveryJournal{Old: id, New: id, Phase: "prepared"}); err != nil {
		return err
	}
	if err = runitControl(services, "cpa", "d"); err != nil {
		return err
	}
	deadline := time.Now().Add(45 * time.Second)
	for {
		status, err := os.ReadFile(filepath.Join(services, "cpa/supervise/status"))
		if err == nil && len(status) >= 20 && status[19] == 0 {
			break
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("CPA has not stopped; journal retained for independent recovery")
		}
		time.Sleep(250 * time.Millisecond)
	}
	tmp := filepath.Join(root, "cpa/.rescue-current")
	_ = os.Remove(tmp)
	if err = os.Symlink(filepath.Join("releases", id), tmp); err != nil {
		return err
	}
	if err = os.Rename(tmp, filepath.Join(root, "cpa/current")); err != nil {
		return err
	}
	if err = atomicRecoveryJSON(journal, recoveryJournal{Old: id, New: id, Phase: "switched"}); err != nil {
		return err
	}
	if err = runitControl(services, "cpa", "u"); err != nil {
		return err
	}
	client := http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{Proxy: nil}}
	deadline = time.Now().Add(100 * time.Second)
	for {
		response, err := client.Get("http://127.0.0.1:8317/")
		ready := false
		if err == nil {
			response.Body.Close()
			ready = response.StatusCode == 200
		}
		status, statusErr := os.ReadFile(filepath.Join(services, "cpa/supervise/status"))
		manifestRaw, _ := os.ReadFile(filepath.Join(root, "cpa/releases", id, "manifest.json"))
		var manifest recoveryManifest
		_ = json.Unmarshal(manifestRaw, &manifest)
		if statusErr != nil || len(status) < 20 || status[19] != 1 {
			ready = false
		} else {
			pid := binary.LittleEndian.Uint32(status[12:16])
			actual, actualErr := os.Stat(fmt.Sprintf("/proc/%d/exe", pid))
			expected, expectedErr := os.Stat(filepath.Join(root, "cpa/releases", id, manifest.Binary))
			if actualErr != nil || expectedErr != nil || !os.SameFile(actual, expected) {
				ready = false
			}
		}
		if ready {
			_ = os.Remove(filepath.Join(services, "cpa/down"))
			if err = atomicRecoveryJSON(filepath.Join(root, "cpa/task.json"), map[string]any{"phase": "RECOVERED", "running": false, "ok": true, "message": "独立救援已恢复 CPA，接口验证通过"}); err != nil {
				return err
			}
			if err = os.Rename(journal, filepath.Join(root, "cpa/rescue-journal.json")); err != nil {
				return err
			}
			fmt.Println("CPA_RESCUED: verified release and HTTP readiness passed")
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("verified CPA rescue selected but readiness failed; journal retained")
		}
		time.Sleep(time.Second)
	}
}
