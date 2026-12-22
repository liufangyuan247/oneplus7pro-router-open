package hardware

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// Opt-in, isolated workload measurement. Uses only fixture sensors and its
// temporary directory. Never changes routing, services, power or real history.
func TestHardwareResourceProbe(t *testing.T) {
	if os.Getenv("ROUTER_HW_PROBE") != "1" {
		t.Skip("opt-in resource probe")
	}
	enabled := os.Getenv("ROUTER_HW_PROBE_ENABLED") == "1"
	pages, _ := strconv.Atoi(os.Getenv("ROUTER_HW_PROBE_PAGES"))
	if pages < 0 || pages > 8 {
		t.Fatal("invalid page count")
	}
	seconds := 65
	if raw := os.Getenv("ROUTER_HW_PROBE_SECONDS"); raw != "" {
		seconds, _ = strconv.Atoi(raw)
	}
	if seconds < 2 || seconds > 70 {
		t.Fatal("invalid probe duration")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(seconds)*time.Second)
	defer cancel()
	directory := t.TempDir()
	m, err := NewMonitor(Config{Directory: directory, Enabled: enabled, ManualSource: true})
	if err != nil {
		t.Fatal(err)
	}
	var latencies []int64
	var latencyMu sync.Mutex
	requests := 0
	mux := http.NewServeMux()
	mux.HandleFunc("/api/snapshot", func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"cpu": 10, "memory": 20, "fixture": true})
	})
	mux.HandleFunc("/api/hardware/summary", func(w http.ResponseWriter, r *http.Request) { _ = json.NewEncoder(w).Encode(m.Summary()) })
	mux.HandleFunc("/api/hardware/history", func(w http.ResponseWriter, r *http.Request) {
		queryctx, stop := context.WithTimeout(r.Context(), time.Second)
		defer stop()
		now := time.Now().UnixMilli()
		history, err := m.History(queryctx, HistoryQuery{Group: "power", From: now - 7200000, To: now + 1})
		if err != nil {
			w.WriteHeader(503)
			return
		}
		_ = json.NewEncoder(w).Encode(history)
	})
	server := httptest.NewServer(mux)
	defer server.Close()
	client := server.Client()
	var wg sync.WaitGroup
	runtime.GC()
	beforeCPU := processTicks()
	beforeIO := processWriteBytes()
	var before runtime.MemStats
	runtime.ReadMemStats(&before)
	started := time.Now()
	for page := 0; page < pages; page++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ticker := time.NewTicker(time.Second)
			defer ticker.Stop()
			tick := 0
			for {
				for _, path := range []string{"/api/snapshot", "/api/hardware/summary", "/api/hardware/history"} {
					if path != "/api/snapshot" && tick%30 != 0 {
						continue
					}
					at := time.Now()
					response, err := client.Get(server.URL + path)
					if err == nil {
						response.Body.Close()
					}
					if path == "/api/snapshot" {
						latencyMu.Lock()
						latencies = append(latencies, time.Since(at).Microseconds())
						requests++
						latencyMu.Unlock()
					}
				}
				tick++
				select {
				case <-ctx.Done():
					return
				case <-ticker.C:
				}
			}
		}()
	}
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	sample := func() {
		now := time.Now()
		p := powerPoint(0, 35, 0, 25)
		p.At = now.UnixMilli()
		p.MonoMS = now.Sub(started).Milliseconds() + 1
		m.Submit(p)
	}
	if enabled {
		now := time.Now()
		m.SubmitObservation(Observation{At: now.UnixMilli(), BootID: "public-fixture-boot", DiskState: Available, Disks: []DiskCounter{{Key: "public-fixture-ufs", Role: "internal", Sectors: 100}}, UptimeSeconds: 100})
		sample()
	}
	for ctx.Err() == nil {
		select {
		case <-ctx.Done():
		case <-ticker.C:
			sample()
		}
	}
	wg.Wait()
	elapsed := time.Since(started)
	cpu := processTicks() - beforeCPU
	var after runtime.MemStats
	runtime.ReadMemStats(&after)
	size := int64(0)
	if store := m.store.Load(); store != nil {
		size = store.Bytes()
	}
	summary := m.Summary()
	sort.Slice(latencies, func(i, j int) bool { return latencies[i] < latencies[j] })
	p95 := int64(0)
	if len(latencies) > 0 {
		p95 = latencies[(len(latencies)-1)*95/100]
	}
	report := map[string]any{"fixtureOnly": true, "enabled": enabled, "pages": pages, "wallSeconds": elapsed.Seconds(), "cpuPercentOneCore": float64(cpu) / 100 / elapsed.Seconds() * 100, "rssBytes": processRSS(), "goHeapBytes": after.HeapAlloc, "goHeapGrowthBytes": int64(after.HeapAlloc) - int64(before.HeapAlloc), "databaseAndWalBytes": size, "processWriteBytes": processWriteBytes() - beforeIO, "droppedSamples": summary.Storage.DroppedSamples, "snapshotP95Microseconds": p95, "snapshotRequests": requests, "storageStatus": summary.Storage.Status, "scope": "isolated fixture, excludes existing sensor/snapshot work, CPU USER_HZ=100"}
	stopctx, stop := context.WithTimeout(context.Background(), 3*time.Second)
	defer stop()
	if err = m.Close(stopctx); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(report)
	if output := os.Getenv("ROUTER_HW_PROBE_REPORT"); output != "" {
		if !filepath.IsAbs(output) {
			t.Fatal("absolute output required")
		}
		if err = os.WriteFile(output, raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
	fmt.Printf("HARDWARE_RESOURCE_REPORT %s\n", raw)
}
func processTicks() uint64 {
	raw, _ := os.ReadFile("/proc/self/stat")
	text := string(raw)
	end := strings.LastIndex(text, ")")
	if end < 0 {
		return 0
	}
	fields := strings.Fields(text[end+1:])
	if len(fields) < 13 {
		return 0
	}
	a, _ := strconv.ParseUint(fields[11], 10, 64)
	b, _ := strconv.ParseUint(fields[12], 10, 64)
	return a + b
}
func processWriteBytes() uint64 {
	raw, _ := os.ReadFile("/proc/self/io")
	for _, line := range strings.Split(string(raw), "\n") {
		f := strings.Fields(line)
		if len(f) == 2 && f[0] == "write_bytes:" {
			v, _ := strconv.ParseUint(f[1], 10, 64)
			return v
		}
	}
	return 0
}
func processRSS() uint64 {
	raw, _ := os.ReadFile("/proc/self/status")
	for _, line := range strings.Split(string(raw), "\n") {
		f := strings.Fields(line)
		if len(f) >= 2 && f[0] == "VmRSS:" {
			v, _ := strconv.ParseUint(f[1], 10, 64)
			return v * 1024
		}
	}
	return 0
}

func TestHardwareReadOnlySourceProbe(t *testing.T) {
	path := os.Getenv("ROUTER_HW_SOURCE_REPORT")
	if path == "" {
		t.Skip("opt-in read-only device capability probe")
	}
	if !filepath.IsAbs(path) {
		t.Fatal("absolute private output required")
	}
	reader := Reader{}
	observation := reader.Observe(time.Now())
	raw, err := json.MarshalIndent(observation, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	fmt.Printf("Read-only source probe: disks=%d USB=%d UFS=%t UID=%d\n", len(observation.Disks), len(observation.USB), observation.UFS != nil, os.Getuid())
}
