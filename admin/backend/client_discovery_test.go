package main

import (
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestAPDiscoveryRestoresDownstreamIdentityWithoutRenamingBridgePeers(t *testing.T) {
	now := time.Now()
	_, lan, _ := net.ParseCIDR("192.168.2.0/24")
	bridge := "00:11:22:33:44:55"
	device := "00:22:33:44:55:66"
	server := &Server{clientDiscovery: map[string]discoveredClient{
		"client": {IP: "192.168.2.131", MAC: device, Seen: now},
	}, clientVendorPrefixes: map[string]string{"00:22:33": "Nintendo"}}
	clients := map[string]ClientInfo{
		"192.168.2.129": {IP: "192.168.2.129", MAC: bridge, ObservedMAC: bridge, Hostname: "Tenda", Source: "DHCP"},
		"192.168.2.131": {IP: "192.168.2.131", MAC: bridge, ObservedMAC: bridge, Hostname: "未知设备", Source: "邻居缓存"},
		"192.168.2.132": {IP: "192.168.2.132", MAC: "02:22:33:44:55:77", ObservedMAC: bridge, Hostname: "OPPO-Pad", Source: "DHCP + AP 桥接"},
	}
	server.enrichClientIdentities(clients, "eth1", lan, now)
	got := clients["192.168.2.131"]
	if got.MAC != device || got.ObservedMAC != bridge || got.Hostname != "Nintendo 设备" || got.NameSource != "厂商识别" || got.IdentityUncertain {
		t.Fatalf("downstream identity = %#v", got)
	}
	applyClientNamesToClients(clients, map[string]string{bridge: "中继", device: "游戏机"})
	if clients["192.168.2.131"].Hostname != "游戏机" || clients["192.168.2.132"].Hostname != "OPPO-Pad" || clients["192.168.2.129"].Hostname != "中继" {
		t.Fatalf("aliases crossed client identities: %#v", clients)
	}
}

func TestAPDiscoveryDiscardsExpiredConflictingAndOutOfLANIdentities(t *testing.T) {
	now := time.Now()
	_, lan, _ := net.ParseCIDR("192.168.2.0/24")
	bridge := "00:11:22:33:44:55"
	server := &Server{clientDiscovery: map[string]discoveredClient{
		"old":     {IP: "192.168.2.131", MAC: "00:22:33:44:55:66", Hostname: "Old device", Seen: now.Add(-clientDiscoveryTTL - time.Second)},
		"a":       {IP: "192.168.2.133", MAC: "00:22:33:44:55:66", Hostname: "Device A", Seen: now},
		"b":       {IP: "192.168.2.133", MAC: "00:22:33:44:55:77", Hostname: "Device B", Seen: now},
		"outside": {IP: "198.51.100.1", MAC: "00:22:33:44:55:88", Seen: now},
	}, clientBridgeMACs: map[string]bool{bridge: true}}
	clients := map[string]ClientInfo{
		"192.168.2.131": {IP: "192.168.2.131", MAC: bridge, ObservedMAC: bridge, Hostname: "未知设备", Source: "邻居缓存"},
	}
	server.enrichClientIdentities(clients, "eth1", lan, now)
	applyClientNamesToClients(clients, map[string]string{bridge: "Wrong bridge alias"})
	got := clients["192.168.2.131"]
	if len(clients) != 1 || !got.IdentityUncertain || got.Hostname != "未知设备" || got.CustomName {
		t.Fatalf("stale or ambiguous identity was trusted: %#v", clients)
	}
}

func TestAPDiscoveryDoesNotInferVendorFromRandomMAC(t *testing.T) {
	server := &Server{clientVendorPrefixes: map[string]string{"02:22:33": "Wrong vendor"}}
	clients := map[string]ClientInfo{"192.168.2.132": {IP: "192.168.2.132", MAC: "02:22:33:44:55:66", Hostname: "未知设备", Source: "DHCP"}}
	_, lan, _ := net.ParseCIDR("192.168.2.0/24")
	server.enrichClientIdentities(clients, "eth1", lan, time.Now())
	if clients["192.168.2.132"].NameSource != "" || clients["192.168.2.132"].Hostname != "未知设备" {
		t.Fatal("random MAC was assigned an invented vendor")
	}
}

func TestAPSnapshotCannotOverwriteReassignedDHCPIdentity(t *testing.T) {
	now := time.Now()
	server := &Server{clientDiscovery: map[string]discoveredClient{"old-ap-row": {IP: "192.168.2.131", MAC: "00:11:22:33:44:55", Hostname: "Previous device", Seen: now.Add(-time.Minute)}}}
	clients := map[string]ClientInfo{"192.168.2.131": {IP: "192.168.2.131", MAC: "00:22:33:44:55:66", Hostname: "Current device", Source: "DHCP"}}
	_, lan, _ := net.ParseCIDR("192.168.2.0/24")
	server.enrichClientIdentities(clients, "eth1", lan, now)
	if got := clients["192.168.2.131"]; got.MAC != "00:22:33:44:55:66" || got.Hostname != "Current device" {
		t.Fatalf("AP cache replaced a valid lease: %#v", got)
	}
}

func TestStaticLeaseStillRestoresIdentityWhileAPDiscoveryUnavailable(t *testing.T) {
	bridge := "00:11:22:33:44:55"
	mac := "00:22:33:44:55:66"
	clients := map[string]ClientInfo{"192.168.2.131": {IP: "192.168.2.131", MAC: bridge, ObservedMAC: bridge, Hostname: "未知设备", Source: "邻居缓存"}}
	server := &Server{clientBridgeMACs: map[string]bool{bridge: true}}
	_, lan, _ := net.ParseCIDR("192.168.2.0/24")
	server.enrichClientIdentities(clients, "eth1", lan, time.Now())
	applyStaticLeasesToClients(clients, map[string]StaticLease{mac: {MAC: mac, IP: "192.168.2.131", Hostname: "Console"}}, "eth1")
	got := clients["192.168.2.131"]
	if got.MAC != mac || got.IdentityUncertain || !got.StaticLease || got.Hostname != "Console" {
		t.Fatalf("static identity lost behind bridge: %#v", got)
	}
}

func TestTendaDiscoveryReusesOrdinaryAuthenticatedSession(t *testing.T) {
	logins := 0
	api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/login/Auth":
			logins++
			if r.Method != http.MethodPost || r.ParseForm() != nil || r.Form.Get("username") != "admin" || r.Form.Get("password") != strings.Repeat("a", 32) {
				t.Error("incorrect web login protocol")
			}
			http.SetCookie(w, &http.Cookie{Name: "session", Value: "fixture", Path: "/"})
			http.Redirect(w, r, "/index.html", http.StatusFound)
		case "/index.html":
			_, _ = w.Write([]byte("<!doctype html><title>AP</title>"))
		case "/goform/getUserList":
			cookie, _ := r.Cookie("session")
			if cookie == nil {
				http.Redirect(w, r, "/login.html", http.StatusFound)
				return
			}
			_, _ = w.Write([]byte(`{"onlineList":[{"devIp":"192.168.2.131","devMac":"00:22:33:44:55:66","devName":"UnKnown"},{"devIp":"192.168.2.132","devMac":"02:22:33:44:55:77","devName":"OPPO-Pad"}]}`))
		default:
			_, _ = w.Write([]byte("<!doctype html><title>Login</title>"))
		}
	}))
	defer api.Close()
	client := discoveryHTTPClient(api.URL)
	defer client.CloseIdleConnections()
	for i := 0; i < 2; i++ {
		rows, err := fetchAPClients(client, clientAPConfig{BaseURL: api.URL, PasswordMD5: strings.Repeat("a", 32)})
		if err != nil || len(rows) != 2 || rows[0].Hostname != "" || rows[1].Hostname != "OPPO-Pad" {
			t.Fatalf("client table: %#v %v", rows, err)
		}
	}
	if logins != 1 {
		t.Fatalf("authenticated %d times, want one reused session", logins)
	}
}

func TestDiscoveryEndpointsCannotUseDNSWANOrCredentialURLs(t *testing.T) {
	_, lan, _ := net.ParseCIDR("192.168.2.0/24")
	for _, endpoint := range []string{"http://127.0.0.1", "https://198.51.100.1", "http://ap.example", "http://admin:password@192.168.2.129", "http://192.168.2.129/other", "http://192.168.2.129/?password=value"} {
		if validDiscoveryAP(clientAPConfig{BaseURL: endpoint, PasswordMD5: strings.Repeat("a", 32)}, lan) {
			t.Fatalf("accepted unexpected AP endpoint %s", endpoint)
		}
	}
	if !validDiscoveryAP(clientAPConfig{BaseURL: "http://192.168.2.129", PasswordMD5: strings.Repeat("a", 32)}, lan) {
		t.Fatal("rejected configured LAN AP")
	}
}
