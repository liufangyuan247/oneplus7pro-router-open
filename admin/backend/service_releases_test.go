package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestServiceControlsCannotRaceReleaseRecovery(t *testing.T) {
	s := &Server{data: t.TempDir(), prefix: t.TempDir()}
	base := filepath.Join(s.data, "service-releases", "cpa")
	os.MkdirAll(base, 0755)
	os.WriteFile(filepath.Join(base, "pending.json"), []byte(`{"phase":"recovery-verifying"}`), 0644)
	for _, action := range []string{"start", "stop", "restart"} {
		w := httptest.NewRecorder()
		r := httptest.NewRequest("POST", "/", strings.NewReader(`{"Name":"cpa","Action":"`+action+`"}`))
		s.serviceAction(w, r)
		if w.Code != http.StatusConflict {
			t.Fatalf("%s must not race recovery: %d %s", action, w.Code, w.Body.String())
		}
	}
}

func TestIsolatedReleaseRejectsUnadoptedAndProtectedServices(t *testing.T) {
	s := &Server{data: t.TempDir(), prefix: t.TempDir()}
	for _, name := range []string{"rclone", "kms", "vlmcsd", "../../kms"} {
		w := httptest.NewRecorder()
		s.startIsolatedRelease(w, name, "upgrade")
		want := http.StatusBadRequest
		if name == "rclone" {
			want = http.StatusConflict
		}
		if w.Code != want {
			t.Fatalf("%s returned %d", name, w.Code)
		}
	}
	for _, name := range []string{"kms", "vlmcsd", "unmanaged"} {
		w := httptest.NewRecorder()
		r := httptest.NewRequest("POST", "/", strings.NewReader(`{"service":"`+name+`"}`))
		s.servicesUpgradeAPI(w, r)
		if w.Code != http.StatusConflict {
			t.Fatalf("unsafe fallback for %s: %d", name, w.Code)
		}
	}
}

func TestIsolatedReleaseMetadataAndProgress(t *testing.T) {
	s := &Server{data: t.TempDir()}
	base := filepath.Join(s.data, "service-releases", "openlist")
	for _, pointer := range []string{"current", "previous"} {
		dir := filepath.Join(base, pointer)
		os.MkdirAll(dir, 0755)
		raw, _ := json.Marshal(serviceReleaseVersion{ID: pointer, Version: "v4.0.0", PackageVersion: "4.0.0"})
		os.WriteFile(filepath.Join(dir, "manifest.json"), raw, 0644)
	}
	raw, _ := json.Marshal(serviceReleaseTask{Running: true, Phase: "PREPARING", Message: "正在准备"})
	os.WriteFile(filepath.Join(base, "task.json"), raw, 0644)
	info := ServiceUpdateInfo{Name: "openlist", LatestVersion: "v4.1.0", CanUpgrade: true}
	s.applyReleaseInfo(&info)
	if info.CurrentVersion != "v4.0.0" || !info.HasBackup || !info.Upgrading || info.UpdateState != "PREPARING" {
		t.Fatalf("metadata: %+v", info)
	}
	if info.CanUpgrade {
		t.Fatal("unverified state migration was offered")
	}
	if s.releaseVersion("kms", "current").ID != "" {
		t.Fatal("protected service accepted")
	}
}

func TestPackagedRcloneDoesNotBecomeCustomBuild(t *testing.T) {
	s := &Server{data: t.TempDir()}
	dir := filepath.Join(s.data, "service-releases", "rclone", "current")
	os.MkdirAll(dir, 0755)
	raw, _ := json.Marshal(serviceReleaseVersion{ID: "baseline", Version: "v1.76.0-termux", PackageVersion: "1.76.0"})
	os.WriteFile(filepath.Join(dir, "manifest.json"), raw, 0644)
	current, base, custom, _ := s.detectVersionInfo("rclone")
	if current != "1.76.0" || base != "1.76.0" || custom {
		t.Fatalf("%s %s custom=%v", current, base, custom)
	}
}

func releaseFixture(t *testing.T, s *Server, name, pointer string, data serviceReleaseVersion) string {
	t.Helper()
	dir := filepath.Join(s.data, "service-releases", name, pointer)
	if err := os.MkdirAll(dir, 0755); err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), raw, 0644); err != nil {
		t.Fatal(err)
	}
	return filepath.Dir(dir)
}

func TestIsolatedServicesHaveFixedBoundary(t *testing.T) {
	for _, name := range []string{"rclone", "qbittorrent", "openlist", "mihomo", "cpa", "cpa-usage-keeper", "aria2", "caddy", "adguardhome", "router-admin", "samba", "pairdrop", "searxng", "browser-mcp"} {
		if !isolatedService(name) {
			t.Fatalf("missing intended service %s", name)
		}
	}
	for _, name := range []string{"kms", "vlmcsd", "sshd", "tailscale", "studioos", "../cpa", "rclone;echo"} {
		if isolatedService(name) {
			t.Fatalf("service crossed fixed boundary: %s", name)
		}
	}
}

func TestAdditionalServicesUseManifestWithoutGenericUpgradeFallback(t *testing.T) {
	for _, name := range []string{"aria2", "caddy", "adguardhome", "router-admin", "samba", "pairdrop", "searxng", "browser-mcp"} {
		t.Run(name, func(t *testing.T) {
			s := &Server{data: t.TempDir(), prefix: t.TempDir()}
			releaseFixture(t, s, name, "current", serviceReleaseVersion{ID: "baseline", Version: "v2.0.0", PackageVersion: "2.0.0"})
			// No executable exists under prefix; getting the version must only
			// read the sealed manifest, including services with no version flag.
			if version := s.detectCurrentVersion(name); version != "v2.0.0" {
				t.Fatalf("version=%s", version)
			}
			info := ServiceUpdateInfo{Name: name, CanUpgrade: true, LatestVersion: "v3.0.0"}
			s.applyReleaseInfo(&info)
			if info.CurrentVersion != "v2.0.0" || info.CanUpgrade || info.UpgradeHint == "" {
				t.Fatalf("unsafe metadata: %+v", info)
			}
			w := httptest.NewRecorder()
			r := httptest.NewRequest("POST", "/", strings.NewReader(`{"service":"`+name+`"}`))
			s.servicesUpgradeAPI(w, r)
			if w.Code != http.StatusConflict {
				t.Fatalf("generic upgrade reached broker: %d %s", w.Code, w.Body.String())
			}
			w = httptest.NewRecorder()
			s.startIsolatedRelease(w, name, "rollback")
			if w.Code != http.StatusConflict {
				t.Fatalf("missing rollback point reached broker: %d", w.Code)
			}
		})
	}
}

func TestReleaseRecoveryStateReflectsReadiness(t *testing.T) {
	cases := []struct {
		name, pending, state, message string
		task                          serviceReleaseTask
		running                       bool
	}{
		{name: "verifying", task: serviceReleaseTask{Phase: "RECOVERING", Running: true, Message: "验证中"}, state: "RECOVERING", message: "验证中", running: true},
		{name: "verified", task: serviceReleaseTask{Phase: "RECOVERED", OK: true}, state: "RECOVERED", message: "确认服务就绪"},
		{name: "old-pointer-only", task: serviceReleaseTask{Phase: "RECOVERED"}, state: "RECOVERY_UNVERIFIED", message: "尚未确认"},
		{name: "failed", task: serviceReleaseTask{Phase: "FAILED", Message: "恢复失败", Error: "readiness failed"}, state: "FAILED", message: "readiness failed"},
		{name: "pending-before-task", task: serviceReleaseTask{Phase: "SUCCEEDED", OK: true}, pending: "recovery-verifying", state: "RECOVERING", message: "验证服务就绪", running: true},
		{name: "ready-checkpoint", task: serviceReleaseTask{Phase: "RECOVERED", OK: true}, pending: "recovery-ready", state: "RECOVERING", message: "验证服务就绪", running: true},
		{name: "failed-journal", task: serviceReleaseTask{Phase: "RECOVERING", Running: true}, pending: "recovery-failed", state: "FAILED", message: "未通过就绪"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := &Server{data: t.TempDir(), prefix: t.TempDir()}
			base := releaseFixture(t, s, "openlist", "current", serviceReleaseVersion{ID: "baseline", Version: "v4.2.10"})
			raw, _ := json.Marshal(tc.task)
			if err := os.WriteFile(filepath.Join(base, "task.json"), raw, 0644); err != nil {
				t.Fatal(err)
			}
			if tc.pending != "" {
				raw, _ = json.Marshal(map[string]string{"phase": tc.pending})
				if err := os.WriteFile(filepath.Join(base, "pending.json"), raw, 0644); err != nil {
					t.Fatal(err)
				}
			}
			info := ServiceUpdateInfo{Name: "openlist", CanUpgrade: true}
			s.applyReleaseInfo(&info)
			if info.UpdateState != tc.state || info.Upgrading != tc.running || !strings.Contains(info.UpdateMessage, tc.message) {
				t.Fatalf("state=%+v", info)
			}
			if tc.pending != "" {
				if info.CanUpgrade {
					t.Fatal("upgrade allowed before recovery completed")
				}
				w := httptest.NewRecorder()
				s.startIsolatedRelease(w, "openlist", "upgrade")
				if w.Code != http.StatusConflict {
					t.Fatalf("pending recovery reached broker: %d", w.Code)
				}
			} else if tc.task.Phase == "RECOVERED" && !tc.task.OK {
				if info.CanUpgrade {
					t.Fatal("unverified recovery offered an upgrade")
				}
				w := httptest.NewRecorder()
				s.startIsolatedRelease(w, "openlist", "upgrade")
				if w.Code != http.StatusConflict {
					t.Fatalf("unverified recovery reached broker: %d", w.Code)
				}
			}
		})
	}
}

func TestUnmanagedAndMalformedReleaseStateFailClosed(t *testing.T) {
	s := &Server{data: t.TempDir(), prefix: t.TempDir()}
	info := ServiceUpdateInfo{Name: "caddy", CurrentVersion: "2.11.9", CanUpgrade: true, HasBackup: true}
	s.applyReleaseInfo(&info)
	if info.CurrentVersion != "2.11.9" || info.CanUpgrade || info.HasBackup {
		t.Fatalf("unsafe unmanaged metadata: %+v", info)
	}
	base := releaseFixture(t, s, "openlist", "current", serviceReleaseVersion{ID: "baseline", Version: "v4.2.10"})
	os.WriteFile(filepath.Join(base, "task.json"), []byte("{broken"), 0644)
	info = ServiceUpdateInfo{Name: "openlist", CanUpgrade: true}
	s.applyReleaseInfo(&info)
	if info.CanUpgrade || info.UpdateState != "FAILED" || !strings.Contains(info.UpdateMessage, "状态损坏") {
		t.Fatalf("corrupt task ignored: %+v", info)
	}
	w := httptest.NewRecorder()
	s.startIsolatedRelease(w, "openlist", "upgrade")
	if w.Code != http.StatusConflict {
		t.Fatalf("corrupt state reached broker: %d", w.Code)
	}
	os.WriteFile(filepath.Join(base, "pending.json"), []byte("{broken"), 0644)
	s.applyReleaseInfo(&info)
	if info.Upgrading || !strings.Contains(info.UpdateMessage, "恢复记录损坏") {
		t.Fatalf("corrupt journal ignored: %+v", info)
	}
}

func TestOriginalLauncherRecoveryRequiresMigrationBeforePublishing(t *testing.T) {
	s := &Server{data: t.TempDir(), prefix: t.TempDir()}
	base := releaseFixture(t, s, "openlist", "current", serviceReleaseVersion{ID: "current", Version: "v4.2.10"})
	releaseFixture(t, s, "openlist", "previous", serviceReleaseVersion{ID: "previous", Version: "v4.2.9"})
	for _, contents := range []string{`{"isolated":false,"migrationRolledBack":true,"baseline":"current"}`, `{broken`} {
		if err := os.WriteFile(filepath.Join(base, "migration-state.json"), []byte(contents), 0644); err != nil {
			t.Fatal(err)
		}
		info := ServiceUpdateInfo{Name: "openlist", CanUpgrade: true}
		s.applyReleaseInfo(&info)
		if info.CanUpgrade || info.HasBackup || info.UpdateState != "MIGRATION_REQUIRED" || info.UpdateMessage == "" {
			t.Fatalf("migration fallback presented as isolated: %+v", info)
		}
		for _, action := range []string{"upgrade", "rollback"} {
			w := httptest.NewRecorder()
			s.startIsolatedRelease(w, "openlist", action)
			if w.Code != http.StatusConflict {
				t.Fatalf("incomplete migration reached broker: %s %d", action, w.Code)
			}
		}
	}
	if err := os.WriteFile(filepath.Join(base, "migration-state.json"), []byte(`{"isolated":true}`), 0644); err != nil {
		t.Fatal(err)
	}
	info := ServiceUpdateInfo{Name: "openlist"}
	s.applyReleaseInfo(&info)
	if !info.CanUpgrade || !info.HasBackup || info.UpdateState == "MIGRATION_REQUIRED" {
		t.Fatalf("completed migration still blocked: %+v", info)
	}
}
