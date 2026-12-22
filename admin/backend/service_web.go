package main

import (
	"encoding/json"
	"fmt"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

type serviceWebTarget struct {
	Scheme string `json:"scheme"`
	Port   int    `json:"port"`
	Path   string `json:"path,omitempty"`
}

var webServices = map[string]bool{
	"openlist": true, "pairdrop": true, "adguardhome": true, "rclone": true,
	"aria2": true, "cpa": true, "cpa-usage-keeper": true, "searxng": true,
	"studioos": true, "mihomo": true, "qbittorrent": true, "caddy": true,
	"router-admin": true,
}

func (s *Server) loadServiceWeb() error {
	data, err := os.ReadFile(filepath.Join(s.data, "admin", "service-web.json"))
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if len(data) > 16384 {
		return fmt.Errorf("service web configuration exceeds size limit")
	}
	var config struct {
		Version  int                         `json:"version"`
		Services map[string]serviceWebTarget `json:"services"`
	}
	if json.Unmarshal(data, &config) != nil || config.Version != 1 {
		return fmt.Errorf("invalid service web configuration")
	}
	for name, target := range config.Services {
		if !webServices[name] || target.Scheme != "https" || target.Port < 1024 || target.Port > 65535 {
			return fmt.Errorf("invalid HTTPS entry for %s", name)
		}
		u, err := url.Parse(target.Path)
		if err != nil || u.Scheme != "" || u.Host != "" || u.User != nil || u.RawQuery != "" || strings.HasPrefix(target.Path, "//") || (target.Path != "" && !strings.HasPrefix(target.Path, "/")) {
			return fmt.Errorf("invalid web path for %s", name)
		}
	}
	s.serviceWeb = config.Services
	return nil
}

func (s *Server) serviceWebEntry(info *ServiceInfo) {
	if !webServices[info.Name] {
		info.WebURL = ""
		return
	}
	// These native endpoints already exist independently of the optional proxy.
	if info.Name == "router-admin" || info.Name == "mihomo" || info.Name == "studioos" {
		address := os.Getenv("ROUTER_ADMIN_HTTPS_LISTEN")
		if info.Name == "studioos" {
			address = os.Getenv("ROUTER_STUDIO_HTTPS_LISTEN")
		}
		if _, port, err := net.SplitHostPort(address); err == nil {
			if value, err := strconv.Atoi(port); err == nil && value > 0 {
				info.SecureWebURL = ":" + port
			}
		} else if info.Name == "mihomo" {
			info.WebURL = ":9090"
		}
		if info.Name == "mihomo" {
			info.WebURL = ":9090" + mihomoDashboardPrefix
			if info.SecureWebURL != "" {
				info.SecureWebURL += mihomoDashboardPrefix
			}
		}
	}
	if info.Name == "aria2" {
		info.WebURL = ":6880" // Browser UI, not the loopback JSON-RPC listener.
	}
	if target, ok := s.serviceWeb[info.Name]; ok {
		info.SecureWebURL = fmt.Sprintf(":%d%s", target.Port, target.Path)
	}
}
