package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const clientDiscoveryTTL = 3 * time.Minute

type clientAPConfig struct {
	BaseURL     string `json:"baseURL"`
	PasswordMD5 string `json:"passwordMD5"`
	BridgeMAC   string `json:"bridgeMAC"`
}

type clientDiscoveryConfig struct {
	APs            []clientAPConfig  `json:"aps"`
	VendorPrefixes map[string]string `json:"vendorPrefixes"`
}

type discoveredClient struct {
	IP, MAC, Hostname, AP string
	Seen                  time.Time
}

var errAPAuthentication = errors.New("AP authentication unavailable; check private discovery configuration")

func knownClientName(name string) bool {
	name = strings.TrimSpace(name)
	return validClientDisplayName(name) && name != "*" && name != "未知设备" && name != "固定 IP 客户端" && !strings.EqualFold(name, "unknown") && !strings.EqualFold(name, "unknown device")
}

func validDiscoveryAP(ap clientAPConfig, lan *net.IPNet) bool {
	u, err := url.Parse(ap.BaseURL)
	if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Path != "" && u.Path != "/") || (u.Scheme != "http" && u.Scheme != "https") {
		return false
	}
	ip := net.ParseIP(u.Hostname())
	if ip == nil || ip.To4() == nil || lan == nil || !lan.Contains(ip) || ip.IsLoopback() || ip.IsMulticast() || ip.IsUnspecified() {
		return false
	}
	if len(ap.PasswordMD5) != 32 {
		return false
	}
	for _, ch := range ap.PasswordMD5 {
		if !strings.ContainsRune("0123456789abcdefABCDEF", ch) {
			return false
		}
	}
	return true
}

func discoveryHTTPClient(base string) *http.Client {
	jar, _ := cookiejar.New(nil)
	origin, _ := url.Parse(base)
	return &http.Client{
		Timeout: 4 * time.Second,
		Jar:     jar,
		Transport: &http.Transport{Proxy: nil, DialContext: (&net.Dialer{Timeout: 2 * time.Second}).DialContext,
			MaxIdleConns: 2, MaxIdleConnsPerHost: 1, IdleConnTimeout: 90 * time.Second, ResponseHeaderTimeout: 3 * time.Second},
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) > 3 || req.URL.Scheme != origin.Scheme || req.URL.Host != origin.Host {
				return errors.New("AP redirect outside configured origin")
			}
			return nil
		},
	}
}

func apResponse(client *http.Client, req *http.Request) ([]byte, error) {
	res, err := client.Do(req)
	if err != nil {
		return nil, errors.New("AP request failed") // Never log credential bodies or cookie headers.
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("AP returned HTTP %d", res.StatusCode)
	}
	const limit = 256 * 1024
	data, err := io.ReadAll(io.LimitReader(res.Body, limit+1))
	if len(data) > limit {
		return nil, errors.New("AP response too large")
	}
	return data, err
}

func fetchAPClients(client *http.Client, ap clientAPConfig) ([]discoveredClient, error) {
	base := strings.TrimRight(ap.BaseURL, "/")
	readList := func() ([]discoveredClient, error) {
		req, _ := http.NewRequest(http.MethodGet, base+"/goform/getUserList?modules=onlineList", nil)
		data, err := apResponse(client, req)
		if err != nil {
			return nil, err
		}
		var list struct {
			OnlineList *[]struct {
				IP   string `json:"devIp"`
				MAC  string `json:"devMac"`
				Name string `json:"devName"`
			} `json:"onlineList"`
		}
		if json.Unmarshal(data, &list) != nil || list.OnlineList == nil {
			return nil, errAPAuthentication
		}
		if len(*list.OnlineList) > 512 {
			return nil, errors.New("AP client list too large")
		}
		out := make([]discoveredClient, 0, len(*list.OnlineList))
		for _, row := range *list.OnlineList {
			ip := net.ParseIP(strings.TrimSpace(row.IP))
			mac, err := normalizeClientMAC(row.MAC)
			if ip == nil || ip.To4() == nil || ip.IsUnspecified() || err != nil {
				continue
			}
			name := strings.TrimSpace(row.Name)
			if !knownClientName(name) {
				name = ""
			}
			out = append(out, discoveredClient{IP: ip.String(), MAC: mac, Hostname: name, Seen: time.Now()})
		}
		return out, nil
	}
	rows, err := readList()
	if !errors.Is(err, errAPAuthentication) {
		return rows, err
	}
	// Follow the ordinary Tenda web login protocol, once. An authentication
	// failure disables this connector until restart, avoiding password lockouts.
	req, _ := http.NewRequest(http.MethodPost, base+"/login/Auth", strings.NewReader(url.Values{"username": {"admin"}, "password": {ap.PasswordMD5}}.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
	req.Header.Set("Referer", base+"/login.html")
	data, err := apResponse(client, req)
	if err != nil {
		return nil, err
	}
	var result struct {
		Code int `json:"errCode"`
	}
	if json.Unmarshal(data, &result) == nil && result.Code != 0 {
		return nil, errAPAuthentication
	}
	return readList()
}

func (s *Server) startClientDiscovery() {
	encoded, err := os.ReadFile(filepath.Join(s.data, "admin", "client-discovery.json"))
	if err != nil {
		return
	}
	var cfg clientDiscoveryConfig
	if len(encoded) > 64*1024 || json.Unmarshal(encoded, &cfg) != nil || len(cfg.APs) > 4 {
		log.Print("Client discovery: invalid private configuration")
		return
	}
	_, lan, _ := net.ParseCIDR(s.loadNetworkDraft().LANAddress)
	s.clientDiscoveryMu.Lock()
	s.clientDiscovery = make(map[string]discoveredClient)
	s.clientVendorPrefixes = cfg.VendorPrefixes
	s.clientBridgeMACs = make(map[string]bool)
	for _, ap := range cfg.APs {
		if mac, err := normalizeClientMAC(ap.BridgeMAC); err == nil {
			s.clientBridgeMACs[mac] = true
		}
	}
	s.clientDiscoveryMu.Unlock()
	for _, ap := range cfg.APs {
		if !validDiscoveryAP(ap, lan) {
			log.Print("Client discovery: AP must be a configured LAN IPv4 address")
			continue
		}
		go func(ap clientAPConfig) {
			client := discoveryHTTPClient(ap.BaseURL)
			defer client.CloseIdleConnections()
			for {
				rows, err := fetchAPClients(client, ap)
				if errors.Is(err, errAPAuthentication) {
					log.Print("Client discovery: authentication failed; connector stopped")
					return
				}
				if err == nil {
					s.clientDiscoveryMu.Lock()
					for key, row := range s.clientDiscovery {
						if row.AP == ap.BaseURL || time.Since(row.Seen) > clientDiscoveryTTL {
							delete(s.clientDiscovery, key)
						}
					}
					for _, row := range rows {
						if lan.Contains(net.ParseIP(row.IP)) {
							row.AP = ap.BaseURL
							// Preserve contradictory rows for the conflict check rather
							// than silently choosing the last MAC reported for an IP.
							s.clientDiscovery[ap.BaseURL+"\n"+row.IP+"\n"+row.MAC] = row
						}
					}
					s.clientDiscoveryMu.Unlock()
				}
				time.Sleep(time.Minute)
			}
		}(ap)
	}
}

func (s *Server) enrichClientIdentities(clients map[string]ClientInfo, iface string, lan *net.IPNet, now time.Time) {
	s.clientDiscoveryMu.RLock()
	defer s.clientDiscoveryMu.RUnlock()
	counts := make(map[string]int)
	for _, c := range clients {
		if c.ObservedMAC != "" {
			counts[c.ObservedMAC]++
		}
	}
	for ip, c := range clients {
		if c.Source == "邻居缓存" && (counts[c.ObservedMAC] > 1 || s.clientBridgeMACs[c.MAC]) {
			c.IdentityUncertain = true
			c.Source = "邻居缓存 · 中继 MAC，终端身份待识别"
			clients[ip] = c
		}
	}
	fresh := make(map[string]discoveredClient)
	conflicts := make(map[string]bool)
	for _, row := range s.clientDiscovery {
		ip := row.IP
		parsed := net.ParseIP(ip)
		if parsed == nil || lan == nil || !lan.Contains(parsed) || now.Sub(row.Seen) > clientDiscoveryTTL || row.Seen.After(now.Add(time.Second)) {
			continue
		}
		if prior, exists := fresh[ip]; exists && prior.MAC != row.MAC {
			conflicts[ip] = true
		}
		fresh[ip] = row
	}
	for ip, row := range fresh {
		if conflicts[ip] {
			continue
		}
		c := clients[ip]
		// A recent AP snapshot must not replace a trusted lease after an IP
		// has been reassigned. Repeater-only ARP identities may be repaired.
		if c.MAC != "" && c.MAC != row.MAC && (strings.HasPrefix(c.Source, "DHCP") || c.StaticLease) {
			continue
		}
		if c.MAC != row.MAC {
			c.Hostname = ""
			c.NameSource = ""
		}
		c.IP, c.MAC, c.Interface = ip, row.MAC, iface
		c.IdentityUncertain = false
		c.State = "在线"
		if c.Source == "" || !strings.HasPrefix(c.Source, "DHCP") {
			c.Source = "AP 客户端表"
		}
		if c.ObservedMAC != "" && c.ObservedMAC != row.MAC && !strings.Contains(c.Source, "AP 桥接") {
			c.Source += " + AP 桥接"
		}
		if !knownClientName(c.Hostname) && knownClientName(row.Hostname) {
			c.Hostname, c.NameSource = row.Hostname, "AP 客户端表"
		}
		clients[ip] = c
	}
	for ip, c := range clients {
		if !knownClientName(c.Hostname) && !c.IdentityUncertain {
			mac, err := net.ParseMAC(c.MAC)
			if err == nil && len(mac) == 6 && mac[0]&2 == 0 {
				if vendor := strings.TrimSpace(s.clientVendorPrefixes[strings.ToLower(c.MAC[:8])]); validClientDisplayName(vendor) {
					c.Hostname, c.NameSource = vendor+" 设备", "厂商识别"
					c.Source += " · 厂商识别"
				}
			}
		}
		if c.Hostname == "" {
			c.Hostname = "未知设备"
		}
		clients[ip] = c
	}
}

func (s *Server) clientMACOnlyUncertain(mac string) bool {
	uncertain := false
	for _, client := range s.readClients() {
		if client.MAC != mac {
			continue
		}
		if !client.IdentityUncertain {
			return false
		}
		uncertain = true
	}
	return uncertain
}
