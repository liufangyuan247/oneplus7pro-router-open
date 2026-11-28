package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os/exec"
	"path/filepath"
	"time"
)

type TailscaleUpdatePolicy struct {
	Enabled bool `json:"enabled"`
	Hour    int  `json:"hour"`
}

type TailscaleUpgradeTask struct {
	ID              string                `json:"id,omitempty"`
	Kind            string                `json:"kind,omitempty"`
	Phase           string                `json:"phase"`
	Running         bool                  `json:"running"`
	OK              bool                  `json:"ok"`
	Version         string                `json:"version,omitempty"`
	FromVersion     string                `json:"fromVersion,omitempty"`
	TargetVersion   string                `json:"targetVersion,omitempty"`
	Message         string                `json:"message,omitempty"`
	Error           string                `json:"error,omitempty"`
	RolledBack      bool                  `json:"rolledBack,omitempty"`
	StartedAt       string                `json:"startedAt,omitempty"`
	FinishedAt      string                `json:"finishedAt,omitempty"`
	DownloadedBytes int64                 `json:"downloadedBytes,omitempty"`
	TotalBytes      int64                 `json:"totalBytes,omitempty"`
	HasBackup       bool                  `json:"hasBackup"`
	BackupVersion   string                `json:"backupVersion,omitempty"`
	Policy          TailscaleUpdatePolicy `json:"policy"`
}

// Fixed actions only: never interpolate caller paths, versions, or shell commands.
func (s *Server) tailscaleUpgradeCommand(action string, input any) (TailscaleUpgradeTask, error) {
	var task TailscaleUpgradeTask
	if action != "start" && action != "status" && action != "settings" && action != "rollback" && action != "auto" {
		return task, errors.New("无效升级操作")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, filepath.Join(s.prefix, "bin", "su"), "-c", filepath.Join(s.prefix, "bin", "python")+" /data/adb/tailscale/bin/tailscale-upgrade.py "+action)
	if input != nil {
		data, err := json.Marshal(input)
		if err != nil {
			return task, err
		}
		cmd.Stdin = bytes.NewReader(data)
	}
	output, runErr := cmd.Output()
	if err := json.Unmarshal(output, &task); err != nil {
		return task, errors.New("无法读取 Tailscale 升级组件，请检查部署状态")
	}
	if runErr != nil {
		if task.Error != "" {
			return task, errors.New(task.Error)
		}
		return task, errors.New("Tailscale 升级组件执行失败")
	}
	return task, nil
}

func (s *Server) updateTailscaleUpgradeCache(task TailscaleUpgradeTask) {
	// The hourly remote checker may be slow; progress queries must remain responsive.
	if !serviceUpdatesMu.TryLock() {
		return
	}
	defer serviceUpdatesMu.Unlock()
	info := serviceUpdatesCache["tailscale"]
	if info == nil {
		return
	}
	info.Upgrading = task.Running
	info.HasBackup = task.HasBackup
	info.BackupVersion = task.BackupVersion
	if !task.Running && task.Version != "" {
		info.CurrentVersion = "v" + task.Version
		info.BaseVersion = info.CurrentVersion
		info.Upgradable = isNewerVersion(info.CurrentVersion, info.LatestVersion)
	}
}

func (s *Server) startTailscaleUpgrade(w http.ResponseWriter, action string) {
	task, err := s.tailscaleUpgradeCommand(action, nil)
	if err != nil {
		jsonOut(w, 503, map[string]string{"error": err.Error()})
		return
	}
	jsonOut(w, http.StatusAccepted, map[string]any{"ok": true, "task": task})
}

func (s *Server) tailscaleUpgradeAPI(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet {
		task, err := s.tailscaleUpgradeCommand("status", nil)
		if err != nil {
			jsonOut(w, 503, map[string]string{"error": err.Error()})
			return
		}
		s.updateTailscaleUpgradeCache(task)
		jsonOut(w, 200, task)
		return
	}
	if !method(w, r, http.MethodPut) {
		return
	}
	var policy TailscaleUpdatePolicy
	var payload struct {
		Enabled *bool `json:"enabled"`
		Hour    *int  `json:"hour"`
	}
	if err := decodeJSON(r, &payload); err != nil || payload.Enabled == nil || payload.Hour == nil {
		jsonOut(w, 400, map[string]string{"error": "请提供自动安装开关和维护时刻"})
		return
	}
	policy.Enabled, policy.Hour = *payload.Enabled, *payload.Hour
	if policy.Hour < 0 || policy.Hour > 23 {
		jsonOut(w, 400, map[string]string{"error": "维护时刻应为 0–23 点（北京时间）"})
		return
	}
	task, err := s.tailscaleUpgradeCommand("settings", policy)
	if err != nil {
		jsonOut(w, 503, map[string]string{"error": err.Error()})
		return
	}
	jsonOut(w, 200, task)
}

func (s *Server) maybeAutoUpgradeTailscale() {
	if _, err := s.tailscaleUpgradeCommand("auto", nil); err != nil {
		fmt.Printf("Tailscale 自动安装检查: %v\n", err)
	}
}
