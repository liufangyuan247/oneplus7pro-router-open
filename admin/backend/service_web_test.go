package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestHTTPSServiceLinksKeepProtocolPorts(t *testing.T) {
	s := &Server{serviceWeb: map[string]serviceWebTarget{"cpa": {Scheme: "https", Port: 18317, Path: "/management.html"}}}
	info := ServiceInfo{Name: "cpa", Port: 8317, WebURL: ":8317"}
	s.serviceWebEntry(&info)
	if info.Port != 8317 || info.WebURL != ":8317" || info.SecureWebURL != ":18317/management.html" {
		t.Fatalf("API listener and browser entry were confused: %#v", info)
	}
	for _, name := range []string{"samba", "sshd", "tailscale", "healthd"} {
		info := ServiceInfo{Name: name, WebURL: ":445"}
		s.serviceWebEntry(&info)
		if info.WebURL != "" {
			t.Fatalf("non-web protocol has an HTTP link: %s", name)
		}
	}
}

func TestNativeTLSLinksAndAriaNgEntry(t *testing.T) {
	t.Setenv("ROUTER_ADMIN_HTTPS_LISTEN", "0.0.0.0:9443")
	t.Setenv("ROUTER_STUDIO_HTTPS_LISTEN", "0.0.0.0:8443")
	s := &Server{}
	for name, want := range map[string]string{"router-admin": ":9443", "studioos": ":8443", "mihomo": ":9443/mihomo-dashboard/", "aria2": ":6880"} {
		info := ServiceInfo{Name: name}
		s.serviceWebEntry(&info)
		got := info.SecureWebURL
		if name == "aria2" {
			got = info.WebURL
		}
		if got != want {
			t.Fatalf("%s entry = %s, want %s", name, got, want)
		}
	}
}

func TestServiceWebConfigRejectsUnsafeTargets(t *testing.T) {
	s := &Server{data: t.TempDir()}
	dir := filepath.Join(s.data, "admin")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	for _, data := range []string{
		`{"version":1,"services":{"sshd":{"scheme":"https","port":18022}}}`,
		`{"version":1,"services":{"cpa":{"scheme":"http","port":8317}}}`,
		`{"version":1,"services":{"cpa":{"scheme":"https","port":18317,"path":"//other.test/"}}}`,
		`{"version":1,"services":{"cpa":{"scheme":"https","port":18317,"path":"/?token=private"}}}`,
	} {
		if err := os.WriteFile(filepath.Join(dir, "service-web.json"), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
		if s.loadServiceWeb() == nil {
			t.Fatalf("unsafe entry accepted: %s", data)
		}
	}
	valid := `{"version":1,"services":{"rclone":{"scheme":"https","port":15573,"path":"/#/dashboard"}}}`
	if err := os.WriteFile(filepath.Join(dir, "service-web.json"), []byte(valid), 0600); err != nil {
		t.Fatal(err)
	}
	if err := s.loadServiceWeb(); err != nil {
		t.Fatal(err)
	}
}
