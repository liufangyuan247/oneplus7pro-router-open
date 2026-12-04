package main

import (
	"bytes"
	"context"
	"encoding/json"
	"image/png"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"gopkg.in/yaml.v3"
)

func poolRelayFixture(t *testing.T) (*Server, SubscriptionStore) {
	t.Helper()
	s, store := poolFixture(t)
	store.PoolMode = true
	store.Items[1].PoolEnabled = boolPointer(true)
	excluded := testSubscriptionRecord("excluded", "未入池", "https://excluded.invalid/secret", true)
	excluded.PoolEnabled = boolPointer(false)
	store.Items = append(store.Items, excluded)
	writeTestFile(t, s.subscriptionCachePath("airport"), `secret: vendor-secret
proxy-providers: {private: {type: http, url: 'https://vendor.invalid/private-url'}}
rules: ['MATCH,Vendor Group']
proxies:
  - {name: 日本1, type: vless, server: jp1.example, port: 443, uuid: test-uuid, tls: true, reality-opts: {public-key: test-key, short-id: abcdef}, interface-name: ppp0}
  - {name: 日本2, type: ss, server: jp2.example, port: 443, password: private-password}
  - {name: '剩余流量: 100GB', type: ss, server: metadata.example, port: 443}
`)
	manifest, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(manifest)
	writeTestFile(t, s.nodePoolPath(), string(raw))
	writeTestFile(t, filepath.Join(s.data, "mihomo", "config.yaml"), `interface-name: ppp0
mixed-port: 17890
external-controller: 127.0.0.1:9091
secret: router-controller-secret
external-ui: ui
tun: {enable: true, device: op7tun, auto-route: true, include-uid: [0]}
listeners: [{name: cpa, type: mixed, port: 17891, proxy: AI}]
proxy-providers: {pool-vps: {type: file, path: './subscription-cache/vps.yaml'}}
sniffer: {enable: true, parse-pure-ip: true}
dns:
  enable: true
  listen: 127.0.0.1:1053
  enhanced-mode: fake-ip
  nameserver: ['https://1.1.1.1/dns-query#家庭RULE']
  nameserver-policy: {'geosite:cn': ['223.5.5.5'], '+.chatgpt.com': ['https://1.1.1.1/dns-query#AI'], '+.cloudcode-pa.googleapis.com': ['https://1.1.1.1/dns-query#Antigravity'], '+.sankuai.com': ['119.29.29.29']}
rules:
  - 'AND,((NETWORK,UDP),(DST-PORT,443),(DOMAIN-SUFFIX,youtube.com)),REJECT'
  - DOMAIN-SUFFIX,chatgpt.com,AI
  - DOMAIN-SUFFIX,cloudcode-pa.googleapis.com,Antigravity
  - GEOSITE,CN,DIRECT
  - GEOIP,CN,DIRECT
  - MATCH,家庭RULE
  - DOMAIN-SUFFIX,sankuai.com,DIRECT
proxy-groups:
`+manifest.GroupsYAML)
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	return s, store
}

func TestPoolRelayExportsPortableNodesAndLocalPolicy(t *testing.T) {
	s, store := poolRelayFixture(t)
	before := map[string][]byte{}
	for _, name := range []string{s.nodePoolPath(), s.subscriptionCachePath("vps"), s.subscriptionCachePath("airport"), filepath.Join(s.data, "mihomo", "config.yaml")} {
		before[name], _ = os.ReadFile(name)
	}
	doc, err := s.poolRelayConfig(store)
	if err != nil {
		t.Fatal(err)
	}
	if len(doc.Proxies) != 3 {
		t.Fatalf("node count = %d", len(doc.Proxies))
	}
	if doc.Proxies[0]["name"] != "[VPS] KR-Seoul-VPS" || doc.Proxies[0]["password"] != "private-password" {
		t.Fatal("VPS identity or credentials lost")
	}
	if doc.Proxies[1]["uuid"] != "test-uuid" || doc.Proxies[1]["reality-opts"].(map[string]any)["public-key"] != "test-key" {
		t.Fatal("nested protocol credentials lost")
	}
	known := map[string]bool{"DIRECT": true, "REJECT": true}
	for _, proxy := range doc.Proxies {
		known[proxy["name"].(string)] = true
	}
	for _, group := range doc.Groups {
		known[group.Name] = true
	}
	for _, group := range doc.Groups {
		if len(group.Use) != 0 || group.Filter != "" {
			t.Fatal("unflattened provider group")
		}
		for _, name := range group.Proxies {
			if !known[name] {
				t.Fatalf("dangling reference in %s", group.Name)
			}
		}
		if group.Name == poolJapanAutoGroup && !reflect.DeepEqual(group.Proxies, []string{"[机场] 日本2"}) {
			t.Fatal("Antigravity fallback expanded beyond verified nodes")
		}
		if group.Name == poolAntigravityGroup && !reflect.DeepEqual(group.Proxies, []string{poolJapanAutoGroup, "[机场] 日本1", "[机场] 日本2"}) {
			t.Fatal("explicit helper group lost while filtering provider nodes")
		}
	}
	var local poolRelayDocument
	_ = yaml.Unmarshal(before[filepath.Join(s.data, "mihomo", "config.yaml")], &local)
	wantRules := []string{
		"DOMAIN-SUFFIX,sankuai.com,DIRECT",
		"AND,((NETWORK,UDP),(DST-PORT,443),(DOMAIN-SUFFIX,youtube.com)),REJECT",
		"DOMAIN-SUFFIX,chatgpt.com,主02 ChatGPT",
		"DOMAIN-SUFFIX,cloudcode-pa.googleapis.com,主03 Antigravity",
		"GEOSITE,CN,DIRECT", "GEOIP,CN,DIRECT", "MATCH,主01 家庭",
	}
	if !reflect.DeepEqual(doc.Rules, wantRules) || doc.DNS["listen"] != nil || doc.DNS["enhanced-mode"] != "fake-ip" {
		t.Fatal("portable routing or DNS semantics changed")
	}
	policies := doc.DNS["nameserver-policy"].(map[string]any)
	if doc.DNS["direct-nameserver-follow-policy"] != true || policies["+.sankuai.com"] != "system" || !reflect.DeepEqual(policies["geosite:cn"], []any{"223.5.5.5"}) {
		t.Fatal("corporate DNS must use system while retaining the GeoSite policy")
	}
	if policies["+.chatgpt.com"].([]any)[0] != "https://1.1.1.1/dns-query#主02 ChatGPT" || policies["+.cloudcode-pa.googleapis.com"].([]any)[0] != "https://1.1.1.1/dns-query#主03 Antigravity" {
		t.Fatal("DNS must use the same numbered groups as routing")
	}
	for _, group := range doc.Groups {
		if group.Name == "家庭RULE" || group.Name == "AI" || group.Name == "Antigravity" {
			t.Fatal("router compatibility selector leaked into client profile")
		}
	}
	raw, err := yaml.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	policyStart := bytes.Index(raw, []byte("nameserver-policy:\n"))
	if policyStart < 0 {
		t.Fatal("serialized DNS policy missing")
	}
	policyLines := strings.SplitN(string(raw[policyStart:]), "\n", 3)
	if len(policyLines) < 2 || strings.TrimSpace(policyLines[1]) != "+.sankuai.com: system" {
		t.Fatal("corporate DNS must serialize before every other policy, including geosite:cn")
	}
	for _, secret := range []string{"vendor-secret", "private-url", "private-token", "router-controller-secret", "proxy-providers:", "subscription-cache", "ppp0", "17891", "op7tun", "listeners:", "external-controller:", "剩余流量", "未入池"} {
		if bytes.Contains(raw, []byte(secret)) {
			t.Fatalf("nonportable or excluded data: %s", secret)
		}
	}
	if doc.Options["mixed-port"] != 7890 || doc.Options["mode"] != "rule" {
		t.Fatal("wrong client defaults")
	}
	for name, content := range before {
		after, _ := os.ReadFile(name)
		if !bytes.Equal(after, content) {
			t.Fatal("export changed router state")
		}
	}
}

func TestPoolRelayStartsWithCurrentSelectionsWithoutChangingRouter(t *testing.T) {
	s, store := poolRelayFixture(t)
	controller := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/proxies" {
			t.Error("export must only read selections")
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"proxies": map[string]any{
			poolHouseholdGroup:   map[string]string{"type": "Selector", "now": "[VPS] KR-Seoul-VPS"},
			poolChatGPTGroup:     map[string]string{"type": "Selector", "now": "[机场] 日本1"},
			poolAntigravityGroup: map[string]string{"type": "Selector", "now": poolJapanAutoGroup},
		}})
	}))
	defer controller.Close()
	s.mihomoController = controller.URL
	doc, err := s.poolRelayConfig(store)
	if err != nil {
		t.Fatal(err)
	}
	counts := map[string]int{}
	for _, group := range doc.Groups {
		counts[group.Name] = len(group.Proxies)
	}
	s.preferPoolRelaySelections(context.Background(), doc)
	for _, group := range doc.Groups {
		if counts[group.Name] != len(group.Proxies) {
			t.Fatal("selection changed available choices")
		}
		want := map[string]string{poolHouseholdGroup: "[VPS] KR-Seoul-VPS", poolChatGPTGroup: "[机场] 日本1", poolAntigravityGroup: poolJapanAutoGroup}[group.Name]
		if want != "" && group.Proxies[0] != want {
			t.Fatalf("wrong initial choice for %s", group.Name)
		}
	}
	// Controller failure preserves the complete static profile.
	s.mihomoController = "http://127.0.0.1:0"
	s.preferPoolRelaySelections(context.Background(), doc)
	if len(doc.Proxies) != 3 {
		t.Fatal("controller failure dropped nodes")
	}
}

func TestPoolRelayReplacesSourceCapabilitiesAndTracksLocalChanges(t *testing.T) {
	s, store := poolRelayFixture(t)
	var upstreamRequests atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { upstreamRequests.Add(1); w.WriteHeader(410) }))
	defer upstream.Close()
	store.Items[0].RelayToken = "previous-private-capability"
	store.Items[0].URL = upstream.URL
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	s.subscriptionUpdater = func(SubscriptionRecord, bool, bool) ([]byte, error) {
		t.Error("relay invoked updater")
		return nil, nil
	}
	oldPath := relayPath(store.Items[0])
	path := responseRelayPath(t, relayManagement(t, s, poolRelayID, "enable"))
	if !strings.HasPrefix(path, "/sub/pool/") || len(strings.Split(path, "/")[3]) != 43 {
		t.Fatal("invalid pool capability")
	}
	if fetchRelay(s, oldPath).Code != 404 {
		t.Fatal("old per-source capability still works")
	}
	if relayManagement(t, s, "vps", "enable").Code != 409 {
		t.Fatal("pool mode allowed another source link")
	}
	if responseRelayPath(t, relayManagement(t, s, poolRelayID, "enable")) != path {
		t.Fatal("enable rotated stable URL")
	}
	for i := 0; i < 3; i++ {
		if r := fetchRelay(&Server{data: s.data, mihomoController: s.mihomoController}, path); r.Code != 200 || !strings.Contains(r.Body.String(), "[VPS] KR-Seoul-VPS") {
			t.Fatal("persistent unified relay unavailable")
		}
	}
	configPath := filepath.Join(s.data, "mihomo", "config.yaml")
	writeTestFile(t, configPath, strings.ReplaceAll(readText(configPath), "MATCH,家庭RULE", "MATCH,DIRECT"))
	writeTestFile(t, s.subscriptionCachePath("vps"), strings.ReplaceAll(readText(s.subscriptionCachePath("vps")), "private-password", "new-password"))
	r := fetchRelay(s, path)
	if r.Code != 200 || !strings.Contains(r.Body.String(), "MATCH,DIRECT") || !strings.Contains(r.Body.String(), "new-password") {
		t.Fatal("same URL did not follow local changes")
	}
	loaded, _ := s.loadSubscriptionStore()
	public, _ := json.Marshal(s.publicSubscriptions(loaded))
	if bytes.Contains(public, []byte(loaded.PoolRelayToken)) || !bytes.Contains(public, []byte(`"poolRelayEnabled":true`)) {
		t.Fatal("public relay state leaked capability or lost status")
	}
	rotated := responseRelayPath(t, relayManagement(t, s, poolRelayID, "rotate"))
	if rotated == path || fetchRelay(s, path).Code != 404 || fetchRelay(s, rotated).Code != 200 {
		t.Fatal("pool capability rotation failed")
	}
	if responseRelayPath(t, relayManagement(t, s, poolRelayID, "disable")) != "" || fetchRelay(s, rotated).Code != 404 {
		t.Fatal("pool capability revocation failed")
	}
	if upstreamRequests.Load() != 0 {
		t.Fatal("pool relay contacted upstream")
	}
}

func TestPoolRelayMissingSnapshotQRAndAuthorization(t *testing.T) {
	s, _ := poolRelayFixture(t)
	path := responseRelayPath(t, relayManagement(t, s, poolRelayID, "enable"))
	w := httptest.NewRecorder()
	s.mihomoSubscriptionRelay(w, httptest.NewRequest(http.MethodGet, "http://192.0.2.1:9090/api/mihomo/subscriptions/relay?id=pool&qr=1", nil))
	img, err := png.Decode(bytes.NewReader(w.Body.Bytes()))
	if err != nil || img.Bounds().Dx() != 320 {
		t.Fatal("invalid unified QR")
	}
	w = httptest.NewRecorder()
	s.subscriptionRelay(w, httptest.NewRequest(http.MethodHead, path, nil))
	if w.Code != 200 || w.Body.Len() != 0 {
		t.Fatal("HEAD must have metadata without a body")
	}
	req := httptest.NewRequest(http.MethodGet, "http://router.local/api/mihomo/subscriptions/relay?id=pool", nil)
	req.RemoteAddr = "192.168.2.30:5555"
	w = httptest.NewRecorder()
	s.auth(s.mihomoSubscriptionRelay)(w, req)
	if w.Code != 401 {
		t.Fatal("pool relay management bypassed login")
	}
	if fetchRelay(s, strings.Replace(path, "/pool/", "/vps/", 1)).Code != 404 {
		t.Fatal("capability crossed source boundary")
	}
	if err := os.Remove(s.subscriptionCachePath("airport")); err != nil {
		t.Fatal(err)
	}
	if fetchRelay(s, path).Code != 503 || relayManagement(t, s, poolRelayID, "rotate").Code != 409 {
		t.Fatal("missing cache must fail locally")
	}
	loaded, _ := s.loadSubscriptionStore()
	if !strings.Contains(path, loaded.PoolRelayToken) {
		t.Fatal("failed rotation revoked saved capability")
	}
}

func TestPoolRelaySameLinkFollowsPoolMembership(t *testing.T) {
	s, store := poolRelayFixture(t)
	path := responseRelayPath(t, relayManagement(t, s, poolRelayID, "enable"))
	store, _ = s.loadSubscriptionStore()
	store.Items[1].PoolEnabled = boolPointer(false)
	manifest, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	var local map[string]any
	configPath := filepath.Join(s.data, "mihomo", "config.yaml")
	_ = yaml.Unmarshal([]byte(readText(configPath)), &local)
	var groups []map[string]any
	_ = yaml.Unmarshal([]byte(manifest.GroupsYAML), &groups)
	local["proxy-groups"] = groups
	raw, _ := yaml.Marshal(local)
	writeTestFile(t, configPath, string(raw))
	raw, _ = json.Marshal(manifest)
	writeTestFile(t, s.nodePoolPath(), string(raw))
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	// Excluded caches are not needed even if the source was shared previously.
	if err := os.Remove(s.subscriptionCachePath("airport")); err != nil {
		t.Fatal(err)
	}
	r := fetchRelay(s, path)
	var exported poolRelayDocument
	if r.Code != 200 || yaml.Unmarshal(r.Body.Bytes(), &exported) != nil || len(exported.Proxies) != 1 {
		t.Fatal("stable link did not follow pool membership")
	}
	for _, group := range exported.Groups {
		if group.Name == poolJapanAutoGroup && !reflect.DeepEqual(group.Proxies, []string{"REJECT"}) {
			t.Fatal("removed verified source remained an Antigravity candidate")
		}
	}
	if responseRelayPath(t, relayManagement(t, s, poolRelayID, "")) != path {
		t.Fatal("membership change rotated the subscription link")
	}
}

func TestExportPrivatePoolRelayCandidate(t *testing.T) {
	dir := os.Getenv("POOL_RELAY_PRIVATE_SNAPSHOT")
	if dir == "" {
		t.Skip("private snapshot not requested")
	}
	s := &Server{data: dir}
	store, err := s.loadSubscriptionStore()
	if err != nil {
		t.Fatal("snapshot missing")
	}
	doc, err := s.poolRelayConfig(store)
	if err != nil {
		t.Fatal(err)
	}
	// Saved selections avoid reaching any live router from local tests.
	raw, _ := os.ReadFile(filepath.Join(dir, "selections.json"))
	var selections mihomoProxiesData
	_ = json.Unmarshal(raw, &selections)
	for i := range doc.Groups {
		group := &doc.Groups[i]
		if group.Type != "select" {
			continue
		}
		for index, name := range group.Proxies {
			if name == selections.Proxies[group.Name].Now {
				copy(group.Proxies[1:index+1], group.Proxies[:index])
				group.Proxies[0] = name
				break
			}
		}
	}
	raw, err = yaml.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "client.yaml"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	t.Logf("portable profile ready: %d nodes, %d groups, %d rules", len(doc.Proxies), len(doc.Groups), len(doc.Rules))
}
