package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestMonitorFreshnessAndFixedServiceScope(t *testing.T) {
	s := &Server{data: t.TempDir()}
	dir := filepath.Join(s.data, "admin", "monitoring")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"core", "cpa", "kms"} {
		if err := os.WriteFile(filepath.Join(dir, name+".json"), []byte(`{"result":{"ready":true}}`), 0600); err != nil {
			t.Fatal(err)
		}
	}
	stale := time.Now().Add(-10 * time.Minute)
	if err := os.Chtimes(filepath.Join(dir, "cpa.json"), stale, stale); err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	s.monitoring(w, httptest.NewRequest(http.MethodGet, "/api/monitoring", nil))
	var response struct {
		Core     monitorRecord            `json:"core"`
		Services map[string]monitorRecord `json:"services"`
	}
	if json.Unmarshal(w.Body.Bytes(), &response) != nil || w.Code != 200 {
		t.Fatal(w.Body.String())
	}
	if !response.Core.Available || response.Services["cpa"].Available || response.Services["openlist"].Available {
		t.Fatalf("stale/missing data appeared healthy: %#v", response)
	}
	if _, exists := response.Services["kms"]; exists || len(response.Services) != 14 {
		t.Fatal("monitor scope expanded beyond fixed service allowlist")
	}
}

func TestMonitorEventsAreVisibleWarnings(t *testing.T) {
	for text, want := range map[string]string{"monitor traffic warning_sample_stale": "warning", "monitor cpa error_readiness_failed": "error", "monitor keeper ok": "info"} {
		if got := systemLogLevel(text); got != want {
			t.Fatalf("%s level=%s want %s", text, got, want)
		}
	}
}
