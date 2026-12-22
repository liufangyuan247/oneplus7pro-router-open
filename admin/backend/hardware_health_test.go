package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"oneplus-router-admin/hardware"
	"path/filepath"
	"testing"
	"time"
)

func TestHardwareSummaryUsesAuthAndNeverReadsSensorsOnRequests(t *testing.T) {
	m, err := hardware.NewMonitor(hardware.Config{Directory: filepath.Join(t.TempDir(), "history"), Enabled: true, ManualSource: true})
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if err := m.Close(ctx); err != nil {
			t.Error(err)
		}
	}()
	ufs := hardware.UFSObservation{At: time.Now().UnixMilli(), Status: "ok", Fields: map[string]hardware.UFSField{}}
	for name, raw := range map[string]string{"eol_info": "1", "life_time_estimation_a": "2", "life_time_estimation_b": "0x02"} {
		ufs.Fields[name] = hardware.DecodeUFS(name, raw, hardware.Available, "fixture", ufs.At)
	}
	m.SubmitObservation(hardware.Observation{At: ufs.At, UFS: &ufs})
	for deadline := time.Now().Add(time.Second); m.Summary().UFS == nil && time.Now().Before(deadline); {
		time.Sleep(time.Millisecond)
	}
	s := &Server{hardware: m, password: "fixture"}
	unauth := httptest.NewRecorder()
	request := httptest.NewRequest(http.MethodGet, "/api/hardware/summary", nil)
	request.RemoteAddr = "192.0.2.11:1234"
	s.auth(s.hardwareSummary)(unauth, request)
	if unauth.Code != http.StatusUnauthorized {
		t.Fatalf("unprotected summary: %d", unauth.Code)
	}
	for index := 0; index < 20; index++ {
		response := httptest.NewRecorder()
		s.hardwareSummary(response, httptest.NewRequest(http.MethodGet, "/api/hardware/summary", nil))
		if response.Code != 200 {
			t.Fatal(response.Code)
		}
		var summary hardware.Summary
		if err := json.Unmarshal(response.Body.Bytes(), &summary); err != nil {
			t.Fatal(err)
		}
		if summary.UFS == nil || summary.UFS.Fields["life_time_estimation_a"].Used.Low != 10 {
			t.Fatal("cached UFS missing")
		}
	}
	bad := httptest.NewRecorder()
	s.hardwareSummary(bad, httptest.NewRequest(http.MethodGet, "/api/hardware/summary?path=/private", nil))
	if bad.Code != 400 {
		t.Fatal("unexpected input accepted")
	}
}
