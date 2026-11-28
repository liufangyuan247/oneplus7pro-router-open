package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestTailscaleUpgradeRejectsCallerCommands(t *testing.T) {
	s := &Server{}
	for _, action := range []string{"worker", "verify", "start; echo unsafe", "/tmp/script", "status && id"} {
		if _, err := s.tailscaleUpgradeCommand(action, nil); err == nil {
			t.Fatalf("unsafe action accepted: %q", action)
		}
	}
}

func TestTailscalePolicyRejectsPartialAndInvalidSettings(t *testing.T) {
	s := &Server{}
	for _, body := range []string{`{}`, `{"enabled":true}`, `{"hour":4}`, `{"enabled":true,"hour":24}`, `{"enabled":true,"hour":-1}`, `{"enabled":"true","hour":4}`} {
		w := httptest.NewRecorder()
		s.tailscaleUpgradeAPI(w, httptest.NewRequest(http.MethodPut, "/", strings.NewReader(body)))
		if w.Code != http.StatusBadRequest {
			t.Fatalf("invalid policy reached root helper: body=%s status=%d", body, w.Code)
		}
	}
}

func TestFinishedTailscaleTaskRefreshesOnlyLocalVersionCache(t *testing.T) {
	serviceUpdatesMu.Lock()
	old := serviceUpdatesCache
	serviceUpdatesCache = map[string]*ServiceUpdateInfo{"tailscale": {CurrentVersion: "v1.0.0", LatestVersion: "v1.2.0", Upgradable: true}}
	serviceUpdatesMu.Unlock()
	defer func() { serviceUpdatesMu.Lock(); serviceUpdatesCache = old; serviceUpdatesMu.Unlock() }()
	s := &Server{}
	s.updateTailscaleUpgradeCache(TailscaleUpgradeTask{Version: "1.2.0", Phase: "SUCCEEDED", HasBackup: true, BackupVersion: "1.0.0"})
	serviceUpdatesMu.RLock()
	defer serviceUpdatesMu.RUnlock()
	value := serviceUpdatesCache["tailscale"]
	if value.CurrentVersion != "v1.2.0" || value.Upgradable || !value.HasBackup {
		t.Fatalf("bad final cache: %+v", value)
	}
}
