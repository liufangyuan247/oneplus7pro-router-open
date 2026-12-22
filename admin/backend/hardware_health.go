package main

import (
	"context"
	"log"
	"math"
	"net/http"
	"oneplus-router-admin/hardware"
	"os"
	"os/signal"
	"path/filepath"
	"runtime/debug"
	"strconv"
	"syscall"
	"time"
)

type hardwareMonitor = hardware.Monitor

func (s *Server) startHardwareMonitor() {
	version := "development"
	if build, ok := debug.ReadBuildInfo(); ok {
		for _, setting := range build.Settings {
			if setting.Key == "vcs.revision" {
				version = setting.Value
				break
			}
		}
	}
	rules, readErr := hardware.ReadRules(filepath.Join(s.data, "admin", "hardware", "rules.json"))
	if readErr != nil {
		log.Printf("Hardware display rules invalid; existing monitoring retained")
		return
	}
	for name, target := range map[string]*float64{"ROUTER_HW_BATTERY_HIGH": &rules.BatteryHigh, "ROUTER_HW_BATTERY_RECOVER": &rules.BatteryRecover, "ROUTER_HW_CPU_HIGH": &rules.CPUHigh, "ROUTER_HW_CPU_RECOVER": &rules.CPURecover} {
		if raw := env(name, ""); raw != "" {
			value, err := strconv.ParseFloat(raw, 64)
			if err != nil || math.IsNaN(value) || math.IsInf(value, 0) || value < 20 || value > 120 {
				log.Printf("Hardware temperature threshold invalid; existing monitoring retained")
				return
			}
			*target = value
		}
	}
	if rules.BatteryRecover >= rules.BatteryHigh || rules.CPURecover >= rules.CPUHigh {
		log.Printf("Hardware recovery thresholds invalid; existing monitoring retained")
		return
	}
	m, err := hardware.NewMonitor(hardware.Config{Directory: filepath.Join(s.data, "admin", "hardware"), Enabled: env("ROUTER_HW_ENABLED", "1") != "0", Timezone: env("ROUTER_HW_TIMEZONE", "Asia/Shanghai"), Version: version, Rules: &rules})
	if err != nil {
		log.Printf("Hardware monitor configuration unavailable; existing monitoring retained")
		return
	}
	s.hardware = m
}

// Registered once by main, not by test monitors. Normal termination gets a
// bounded final commit. An unexpected power loss is reported as a gap instead.
func (s *Server) hardwareShutdownOnSignal() {
	if s.hardware == nil {
		return
	}
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, os.Interrupt, syscall.SIGTERM)
	go func() {
		<-signals
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = s.hardware.Close(ctx)
		os.Exit(0)
	}()
}

func (s *Server) hardwareSummary(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", http.MethodGet)
		jsonOut(w, http.StatusMethodNotAllowed, map[string]string{"error": "GET required"})
		return
	}
	if len(r.URL.Query()) != 0 {
		jsonOut(w, http.StatusBadRequest, map[string]string{"error": "summary does not accept query parameters"})
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	if s.hardware == nil {
		jsonOut(w, http.StatusOK, hardware.Summary{Status: "unknown", Storage: hardware.StorageQuality{Status: "unavailable", Reason: "monitor_not_initialized"}})
		return
	}
	jsonOut(w, http.StatusOK, s.hardware.Summary())
}
