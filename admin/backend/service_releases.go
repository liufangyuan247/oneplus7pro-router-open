package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const protectedReleaseBroker = "/data/local/router-releases/bin/router-release"

var packageComparisonCache sync.Map

type serviceReleaseVersion struct {
	ID             string            `json:"id"`
	Version        string            `json:"version"`
	PackageVersion string            `json:"packageVersion"`
	BuildInfo      *serviceBuildInfo `json:"buildInfo,omitempty"`
}

type serviceReleaseTask struct {
	ID      string `json:"id"`
	OK      bool   `json:"ok"`
	Running bool   `json:"running"`
	Phase   string `json:"phase"`
	Message string `json:"message"`
	Error   string `json:"error"`
	Invalid bool   `json:"-"`
}

func isolatedService(name string) bool {
	switch name {
	case "rclone", "qbittorrent", "openlist", "mihomo", "cpa", "cpa-usage-keeper",
		"aria2", "caddy", "adguardhome", "router-admin", "samba", "pairdrop", "searxng", "browser-mcp":
		return true
	}
	return false
}

func (s *Server) releaseVersion(name, pointer string) serviceReleaseVersion {
	var data serviceReleaseVersion
	if !isolatedService(name) || (pointer != "current" && pointer != "previous") {
		return data
	}
	raw, err := os.ReadFile(filepath.Join(s.data, "service-releases", name, pointer, "manifest.json"))
	if err == nil {
		_ = json.Unmarshal(raw, &data)
	}
	return data
}

func (s *Server) releaseTask(name string) serviceReleaseTask {
	var data serviceReleaseTask
	if !isolatedService(name) {
		return data
	}
	raw, err := os.ReadFile(filepath.Join(s.data, "service-releases", name, "task.json"))
	if err == nil {
		if json.Unmarshal(raw, &data) != nil {
			data = serviceReleaseTask{Phase: "FAILED", Message: "发布任务状态损坏，等待独立恢复组件检查", Invalid: true}
		}
	} else if !os.IsNotExist(err) {
		data = serviceReleaseTask{Phase: "FAILED", Message: "无法读取发布任务状态，等待独立恢复组件检查", Invalid: true}
	}
	return data
}

func (s *Server) releasePending(name string) (phase string, pending bool) {
	if !isolatedService(name) {
		return "", false
	}
	raw, err := os.ReadFile(filepath.Join(s.data, "service-releases", name, "pending.json"))
	if os.IsNotExist(err) {
		return "", false
	}
	var journal struct {
		Phase string `json:"phase"`
	}
	if err != nil || json.Unmarshal(raw, &journal) != nil || journal.Phase == "" {
		return "invalid", true
	}
	return journal.Phase, true
}

func (s *Server) releaseIsolationState(name string) (bool, string) {
	if !isolatedService(name) {
		return false, "此服务不属于独立发布范围"
	}
	raw, err := os.ReadFile(filepath.Join(s.data, "service-releases", name, "migration-state.json"))
	// Existing adopted releases predate this marker. An explicit rollback marker
	// overrides their manifest until the launcher migration is completed again.
	if os.IsNotExist(err) {
		return true, ""
	}
	var migration struct {
		Isolated *bool `json:"isolated"`
	}
	if err != nil || json.Unmarshal(raw, &migration) != nil || migration.Isolated == nil {
		return false, "无法确认独立目录迁移状态，等待恢复检查"
	}
	if !*migration.Isolated {
		return false, "服务已恢复原启动方式，需重新完成独立目录迁移"
	}
	return true, ""
}

func (s *Server) isolatedUpgradePolicy(name string) (bool, string) {
	if !isolatedService(name) {
		return false, "此服务不属于独立发布范围"
	}
	spec, supported := supportedServiceUpdaters[name]
	if !supported || (spec.GitHubRepo == "" && (!spec.IsAptPackage || spec.AptPackage == "")) {
		return false, "此服务已隔离，须通过校验后的专用构建或导入流程发布"
	}
	if spec.DetectionOnly || s.readServiceBuildInfo(name) != nil {
		return false, "定制构建须通过校验后的专用发布流程，不能安装上游普通二进制"
	}
	return true, ""
}

func (s *Server) startIsolatedRelease(w http.ResponseWriter, name, action string) {
	if !isolatedService(name) || (action != "upgrade" && action != "rollback") {
		jsonOut(w, 400, map[string]string{"error": "无效的独立发布操作"})
		return
	}
	if s.releaseVersion(name, "current").ID == "" {
		jsonOut(w, 409, map[string]string{"error": "此服务尚未接入独立发布，已拒绝修改共享运行环境"})
		return
	}
	if isolated, reason := s.releaseIsolationState(name); !isolated {
		jsonOut(w, http.StatusConflict, map[string]string{"error": reason})
		return
	}
	task := s.releaseTask(name)
	if _, pending := s.releasePending(name); pending || task.Running || task.Phase == "RECOVERING" || (task.Phase == "RECOVERED" && !task.OK) || task.Invalid {
		jsonOut(w, http.StatusConflict, map[string]string{"error": "此服务有未完成的发布或恢复任务，请等待恢复结果"})
		return
	}
	if action == "upgrade" {
		if allowed, reason := s.isolatedUpgradePolicy(name); !allowed {
			jsonOut(w, http.StatusConflict, map[string]string{"error": reason})
			return
		}
	} else if s.releaseVersion(name, "previous").ID == "" {
		jsonOut(w, http.StatusConflict, map[string]string{"error": "此服务没有可用的独立发布回退点"})
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, filepath.Join(s.prefix, "bin", "su"), "-c", protectedReleaseBroker+" "+action+" "+name)
	output, err := cmd.Output()
	var result struct {
		Task  serviceReleaseTask `json:"task"`
		Error string             `json:"error"`
	}
	if parseErr := json.Unmarshal(output, &result); parseErr != nil || err != nil {
		message := result.Error
		if message == "" {
			message = "无法提交独立发布任务，请查看部署组件状态"
		}
		jsonOut(w, 503, map[string]string{"error": message})
		return
	}
	jsonOut(w, http.StatusAccepted, map[string]any{"ok": true, "service": name, "task": result.Task, "message": "已提交后台发布任务，可在服务卡片查看进度；网页关闭不影响任务"})
}

func packageIsNewer(current, latest string) bool {
	if current == "" || latest == "" {
		return false
	}
	key := current + "\x00" + latest
	if value, ok := packageComparisonCache.Load(key); ok {
		return value.(bool)
	}
	// Debian revisions matter even when the upstream program version is unchanged.
	command := exec.Command("dpkg", "--compare-versions", strings.TrimPrefix(current, "v"), "lt", strings.TrimPrefix(latest, "v"))
	newer := command.Run() == nil
	packageComparisonCache.Store(key, newer)
	return newer
}

func (s *Server) applyReleaseInfo(info *ServiceUpdateInfo) {
	if !isolatedService(info.Name) {
		return
	}
	task := s.releaseTask(info.Name)
	pendingPhase, pending := s.releasePending(info.Name)
	info.Upgrading = task.Running || task.Phase == "RECOVERING" || (pending && (pendingPhase == "recovery-verifying" || pendingPhase == "recovery-ready"))
	info.UpdateState = task.Phase
	info.UpdateMessage = ""
	if info.Upgrading || task.Phase == "FAILED" || task.Phase == "ROLLED_BACK" || task.Phase == "RECOVERED" {
		info.UpdateMessage = task.Message
		if task.Error != "" {
			info.UpdateMessage += fmt.Sprintf("：%s", task.Error)
		}
	}
	if task.Phase == "RECOVERED" {
		if !task.OK {
			info.UpdateState = "RECOVERY_UNVERIFIED"
			if info.UpdateMessage == "" {
				info.UpdateMessage = "已恢复版本指针，尚未确认服务就绪"
			}
		} else if info.UpdateMessage == "" {
			info.UpdateMessage = "已恢复并确认服务就绪"
		}
	}
	if pending && (pendingPhase == "recovery-verifying" || pendingPhase == "recovery-ready") {
		info.UpdateState = "RECOVERING"
		if task.Phase != "RECOVERING" || info.UpdateMessage == "" {
			info.UpdateMessage = "正在恢复并验证服务就绪"
		}
	} else if pending && pendingPhase == "recovery-failed" {
		info.Upgrading, info.UpdateState = false, "FAILED"
		if task.Phase != "FAILED" || info.UpdateMessage == "" {
			info.UpdateMessage = "自动恢复未通过就绪检查，请查看恢复日志"
		}
	}
	if pending && pendingPhase == "invalid" {
		info.Upgrading = false
		info.UpdateState, info.UpdateMessage = "FAILED", "发布恢复记录损坏，等待独立恢复组件检查"
	}
	version := s.releaseVersion(info.Name, "current")
	if version.ID == "" {
		info.CanUpgrade = false
		info.HasBackup, info.BackupVersion = false, ""
		info.UpgradeHint = "此服务尚未接入独立发布，不能修改共享运行环境"
		return
	}
	info.CurrentVersion, info.BaseVersion = version.Version, version.Version
	if version.BuildInfo != nil && version.BuildInfo.UpstreamVersion != "" {
		info.BaseVersion = version.BuildInfo.UpstreamVersion
	}
	if spec, ok := supportedServiceUpdaters[info.Name]; ok && spec.IsAptPackage {
		info.CurrentVersion, info.BaseVersion = version.PackageVersion, version.PackageVersion
		info.Upgradable = packageIsNewer(version.PackageVersion, info.LatestVersion)
	} else {
		info.Upgradable = isNewerVersion(info.BaseVersion, info.LatestVersion)
	}
	previous := s.releaseVersion(info.Name, "previous")
	info.HasBackup = previous.ID != "" && previous.ID != version.ID
	info.BackupVersion = previous.Version
	info.CanUpgrade, info.UpgradeHint = s.isolatedUpgradePolicy(info.Name)
	if pending {
		info.CanUpgrade = false
		info.UpgradeHint = "此服务有未完成的发布或恢复任务，请先等待恢复结果"
	} else if task.Invalid {
		info.CanUpgrade = false
		info.UpgradeHint = "发布状态不可用，等待独立恢复组件检查"
	} else if task.Phase == "RECOVERED" && !task.OK {
		info.CanUpgrade = false
		info.UpgradeHint = "服务恢复尚未通过就绪验证，请先等待恢复结果"
	}
	if (info.Name == "openlist" || info.Name == "qbittorrent") && info.Upgradable && compareVersions(version.Version, info.LatestVersion) != 0 {
		var approvals struct {
			Pairs [][]string `json:"compatiblePairs"`
		}
		raw, _ := os.ReadFile(filepath.Join(s.data, "service-releases", info.Name, "state-compatibility.json"))
		_ = json.Unmarshal(raw, &approvals)
		approved := false
		for _, pair := range approvals.Pairs {
			if len(pair) == 2 && ((pair[0] == version.Version && pair[1] == info.LatestVersion) || (pair[1] == version.Version && pair[0] == info.LatestVersion)) {
				approved = true
			}
		}
		if !approved {
			info.CanUpgrade = false
			info.UpgradeHint = "此版本须先验证数据格式兼容性，再通过独立发布流程升级"
		}
	}
	if isolated, reason := s.releaseIsolationState(info.Name); !isolated {
		info.CanUpgrade, info.HasBackup, info.BackupVersion = false, false, ""
		info.UpgradeHint = reason
		if !pending && !info.Upgrading {
			info.UpdateState, info.UpdateMessage = "MIGRATION_REQUIRED", reason
		}
	}
}
