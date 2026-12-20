package main

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

type monitorRecord struct {
	Available bool            `json:"available"`
	Age       int64           `json:"ageSeconds"`
	Status    json.RawMessage `json:"status,omitempty"`
}

func readMonitorRecord(path string, maxAge time.Duration) monitorRecord {
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() > 65536 {
		return monitorRecord{Age: -1}
	}
	age := time.Since(info.ModTime())
	data, err := os.ReadFile(path)
	if err != nil || !json.Valid(data) {
		return monitorRecord{Age: int64(age.Seconds())}
	}
	return monitorRecord{Available: age >= -5*time.Second && age <= maxAge, Age: int64(age.Seconds()), Status: data}
}

func (s *Server) monitoring(w http.ResponseWriter, r *http.Request) {
	if !method(w, r, http.MethodGet) {
		return
	}
	root := filepath.Join(s.data, "admin", "monitoring")
	services := make(map[string]monitorRecord)
	for _, name := range []string{"rclone", "qbittorrent", "openlist", "mihomo", "cpa", "cpa-usage-keeper", "aria2", "caddy", "adguardhome", "router-admin", "samba", "browser-mcp", "pairdrop", "searxng"} {
		services[name] = readMonitorRecord(filepath.Join(root, name+".json"), 300*time.Second)
	}
	jsonOut(w, http.StatusOK, map[string]any{"core": readMonitorRecord(filepath.Join(root, "core.json"), 90*time.Second), "services": services})
}
