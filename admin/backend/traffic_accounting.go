package main

import (
	"fmt"
	"net"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Local WAN sockets include the outer connections of Mihomo/Tailscale.
// They overlap with client traffic and must never be added to it.
type TrafficAccounting struct {
	Available     bool    `json:"available"`
	Epoch         string  `json:"epoch"`
	SampledAt     int64   `json:"sampledAt"`
	WAN           string  `json:"wan"`
	LAN           string  `json:"lan"`
	UploadBytes   uint64  `json:"uploadBytes"`
	DownloadBytes uint64  `json:"downloadBytes"`
	UploadBps     float64 `json:"uploadBps"`
	DownloadBps   float64 `json:"downloadBps"`
}

const routerTrafficKey = "@router"

func parseTrafficCounters(raw string) (TrafficAccounting, map[string]netCounter, error) {
	var meta TrafficAccounting
	lines := strings.Split(strings.TrimSpace(raw), "\n")
	header := strings.Fields(lines[0])
	if len(header) != 5 || header[0] != "v1" {
		return meta, nil, fmt.Errorf("invalid traffic header")
	}
	at, err := strconv.ParseInt(header[2], 10, 64)
	if err != nil || at <= 0 {
		return meta, nil, fmt.Errorf("invalid traffic timestamp")
	}
	meta.Epoch, meta.SampledAt, meta.WAN, meta.LAN = header[1], at, header[3], header[4]
	stats := make(map[string]netCounter)
	seen := make(map[string]bool)
	for _, line := range lines[1:] {
		f := strings.Fields(line)
		if len(f) != 3 {
			return meta, nil, fmt.Errorf("invalid traffic row")
		}
		count, err := strconv.ParseUint(f[2], 10, 64)
		if err != nil || seen[f[0]+" "+f[1]] {
			return meta, nil, fmt.Errorf("invalid traffic counter")
		}
		seen[f[0]+" "+f[1]] = true
		key := f[1]
		if f[0] == "local-up" || f[0] == "local-down" {
			if key != "-" {
				return meta, nil, fmt.Errorf("invalid local counter")
			}
			key = routerTrafficKey
		} else if ip := net.ParseIP(key); ip == nil || ip.To4() == nil {
			return meta, nil, fmt.Errorf("invalid client address")
		}
		counter := stats[key]
		switch f[0] {
		case "up", "local-up":
			counter.rx = count
		case "down", "local-down":
			counter.tx = count
		default:
			return meta, nil, fmt.Errorf("invalid traffic direction")
		}
		stats[key] = counter
	}
	if !seen["local-up -"] || !seen["local-down -"] {
		return meta, nil, fmt.Errorf("incomplete traffic sample")
	}
	for ip := range stats {
		if ip != routerTrafficKey && (!seen["up "+ip] || !seen["down "+ip]) {
			return meta, nil, fmt.Errorf("incomplete client counters")
		}
	}
	return meta, stats, nil
}

func (s *Server) sampleClientTrafficFile() {
	meta, stats, err := parseTrafficCounters(readText(filepath.Join(s.data, "admin", "traffic-counters")))
	if err != nil {
		return
	}
	s.ingestTrafficCounters(meta, stats)
}

func (s *Server) ingestTrafficCounters(meta TrafficAccounting, stats map[string]netCounter) {
	s.clientTrafficMu.Lock()
	defer s.clientTrafficMu.Unlock()
	previous := s.trafficAccounting
	if meta.Epoch == previous.Epoch && meta.SampledAt <= previous.SampledAt {
		return
	}
	if meta.Epoch != previous.Epoch {
		s.clientTrafficSamples = nil
		s.clientTrafficStats = nil
	}
	s.updateClientTrafficLocked(time.Unix(meta.SampledAt, 0), stats)
	local, rate := stats[routerTrafficKey], s.clientTrafficRates[routerTrafficKey]
	meta.UploadBytes, meta.DownloadBytes = local.rx, local.tx
	meta.UploadBps, meta.DownloadBps = round(rate.rx, 1), round(rate.tx, 1)
	s.trafficAccounting = meta
}

func (s *Server) readTrafficAccounting() TrafficAccounting {
	s.clientTrafficMu.Lock()
	defer s.clientTrafficMu.Unlock()
	meta := s.trafficAccounting
	age := time.Since(time.Unix(meta.SampledAt, 0))
	meta.Available = meta.Epoch != "" && age >= -5*time.Second && age <= 20*time.Second
	if !meta.Available {
		meta.UploadBps, meta.DownloadBps = 0, 0
	}
	return meta
}
