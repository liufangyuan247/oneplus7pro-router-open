package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"oneplus-router-admin/hardware"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type hardwareCountingSource struct{ count atomic.Int64 }

func (s *hardwareCountingSource) Observe(at time.Time) hardware.Observation {
	s.count.Add(1)
	return hardware.Observation{At: at.UnixMilli(), BootID: "fixture-only"}
}
func TestT10EveryHardwareEndpointAuthenticatesAndBoundsInput(t *testing.T) {
	source := &hardwareCountingSource{}
	m, err := hardware.NewMonitor(hardware.Config{Directory: filepath.Join(t.TempDir(), "hardware"), Enabled: true, Source: source})
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := m.Close(ctx); err != nil {
			t.Error(err)
		}
	}()
	s := &Server{hardware: m, password: "fixture"}
	handlers := map[string]http.HandlerFunc{"/api/hardware/summary": s.hardwareSummary, "/api/hardware/history": s.hardwareHistory, "/api/hardware/events": s.hardwareEvents, "/api/hardware/events/0123456789abcdef0123456789abcdef": s.hardwareEvent}
	for path, handler := range handlers {
		r := httptest.NewRequest("GET", path, nil)
		r.RemoteAddr = "192.0.2.100:1234"
		w := httptest.NewRecorder()
		s.auth(handler)(w, r)
		if w.Code != 401 {
			t.Fatalf("%s not authenticated: %d", path, w.Code)
		}
	}
	for _, item := range []struct {
		path    string
		handler http.HandlerFunc
	}{{"/api/hardware/history?group=power&from=-1&to=10", s.hardwareHistory}, {"/api/hardware/history?group=../../proc&from=1&to=100", s.hardwareHistory}, {"/api/hardware/history?group=power&from=1&from=2&to=100", s.hardwareHistory}, {"/api/hardware/history?group=power&from=1&to=9223372036854775807", s.hardwareHistory}, {"/api/hardware/events?limit=1000000", s.hardwareEvents}, {"/api/hardware/events?cursor=bad", s.hardwareEvents}, {"/api/hardware/events?path=/proc/self", s.hardwareEvents}, {"/api/hardware/events/../../private", s.hardwareEvent}} {
		w := httptest.NewRecorder()
		item.handler(w, httptest.NewRequest("GET", item.path, nil))
		if w.Code != 400 {
			t.Fatalf("unbounded query %s returned %d", item.path, w.Code)
		}
	}
	for deadline := time.Now().Add(time.Second); source.count.Load() == 0 && time.Now().Before(deadline); {
		time.Sleep(time.Millisecond)
	}
	before := source.count.Load()
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for n := 0; n < 30; n++ {
				w := httptest.NewRecorder()
				s.hardwareSummary(w, httptest.NewRequest("GET", "/api/hardware/summary", nil))
				if w.Code != 200 {
					t.Error(w.Code)
				}
			}
		}()
	}
	wg.Wait()
	if source.count.Load() != before {
		t.Fatal("page count increased sensor polling")
	}
	w := httptest.NewRecorder()
	s.health(w, httptest.NewRequest("GET", "/api/health", nil))
	if w.Code != 200 {
		t.Fatal("liveness tied to history")
	}
}
func TestHardwarePowerCaptureUnitsZerosAndMissingGuard(t *testing.T) {
	p := hardware.Point{At: time.Now().UnixMilli()}
	finishPowerSample(&p, BatteryGuardStatus{Observed: true, ConfiguredEnabled: true, Healthy: false}, false)
	if !p.Valid(hardware.GuardEnabled) || p.Values[hardware.GuardEnabled] != 1 || !p.Valid(hardware.GuardHealthy) || p.Values[hardware.GuardHealthy] != 0 || p.Valid(hardware.GuardLow) {
		t.Fatal("stale guard inferred disabled or valid thresholds")
	}
}
