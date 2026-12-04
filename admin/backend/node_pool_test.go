package main

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"gopkg.in/yaml.v3"
)

func poolFixture(t *testing.T) (*Server, SubscriptionStore) {
	t.Helper()
	s := &Server{data: t.TempDir(), mihomoController: "http://127.0.0.1:0"}
	a := testSubscriptionRecord("vps", "VPS", "https://vps.example/sub?token=private-token", true)
	b := testSubscriptionRecord("airport", "机场", "https://airport.example/sub", true)
	store := SubscriptionStore{Version: 1, ActiveID: a.ID, Items: []SubscriptionRecord{a, b}}
	writeTestFile(t, s.subscriptionCachePath(a.ID), "proxies:\n  - {name: 'KR-Seoul-VPS (JP-compatible)', type: hysteria2, server: kr.example, port: 443, password: private-password}\n")
	writeTestFile(t, s.subscriptionCachePath(b.ID), "proxies:\n  - {name: '日本1', type: ss, server: jp1.example, port: 443, password: private-password}\n  - {name: '日本2', type: ss, server: jp2.example, port: 443, password: private-password}\n  - {name: '剩余流量: 100GB', type: ss, server: metadata.example, port: 443}\n")
	writeTestFile(t, filepath.Join(s.data, "mihomo", "subscription.url"), a.URL)
	writeTestFile(t, filepath.Join(s.data, "mihomo", "antigravity-verified-nodes.json"), `[{"subscriptionId":"airport","name":"日本2"}]`)
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	return s, store
}

func TestNodePoolCombinesSourcesAndRestrictsVerifiedJapan(t *testing.T) {
	s, store := poolFixture(t)
	joined := true
	store.Items[1].PoolEnabled = &joined
	manifest, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	if len(manifest.Nodes) != 3 {
		t.Fatalf("nodes = %#v", manifest.Nodes)
	}
	if manifest.Nodes[0].Name != "[VPS] KR-Seoul-VPS" || manifest.Nodes[0].Region != "韩国" {
		t.Fatalf("incorrect VPS identity: %#v", manifest.Nodes[0])
	}
	var groups []struct {
		Name   string `yaml:"name"`
		Filter string `yaml:"filter"`
	}
	if err := yaml.Unmarshal([]byte(manifest.GroupsYAML), &groups); err != nil {
		t.Fatal(err)
	}
	for _, group := range groups {
		if group.Name == poolJapanAutoGroup {
			filter := regexp.MustCompile(group.Filter)
			if !filter.MatchString("[机场] 日本2") || filter.MatchString("[机场] 日本1") || filter.MatchString("[VPS] KR-Seoul-VPS") {
				t.Fatalf("unsafe Antigravity filter: %s", group.Filter)
			}
		}
	}
	encoded, _ := json.Marshal(manifest)
	for _, secret := range []string{"private-token", "private-password", "jp2.example"} {
		if strings.Contains(string(encoded), secret) {
			t.Fatalf("manifest leaked %s", secret)
		}
	}
	writeTestFile(t, s.nodePoolPath(), string(encoded))
	store.PoolMode = true
	public, _ := json.Marshal(s.publicSubscriptions(store))
	if strings.Contains(string(public), "private-token") || strings.Contains(string(public), "private-password") {
		t.Fatal("public pool leaked credentials")
	}
}

func TestNodePoolRejectsEmptyAndStaleSources(t *testing.T) {
	s, store := poolFixture(t)
	joined := false
	store.Items[0].PoolEnabled = &joined
	if _, err := s.buildNodePool(store); err == nil {
		t.Fatal("empty pool accepted")
	}
	joined = true
	store.Items[0].URL = "https://vps.example/new"
	if _, err := s.buildNodePool(store); err == nil {
		t.Fatal("stale cache accepted")
	}
}

func TestPoolMembershipIsIndependentAndFailureRestoresManifest(t *testing.T) {
	s, store := poolFixture(t)
	store.Items[1].AutoUpdateEnabled = boolPointer(false)
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	calls := 0
	s.subscriptionUpdater = func(item SubscriptionRecord, activate, useCache bool) ([]byte, error) {
		calls++
		if !activate || !useCache {
			t.Fatal("membership change downloaded a subscription")
		}
		return nil, nil
	}
	patch := func(body string) *httptest.ResponseRecorder {
		r := httptest.NewRecorder()
		s.mihomoSubscriptionsV2(r, httptest.NewRequest(http.MethodPatch, "/api/mihomo/subscriptions", strings.NewReader(body)))
		return r
	}
	if r := patch(`{"id":"airport","action":"pool","poolEnabled":true}`); r.Code != 200 {
		t.Fatalf("join failed: %d %s", r.Code, r.Body.String())
	}
	loaded, _ := s.loadSubscriptionStore()
	if !loaded.PoolMode || !subscriptionInPool(loaded, loaded.Items[0]) || !subscriptionInPool(loaded, loaded.Items[1]) || loaded.Items[1].IsAutoUpdateEnabled() {
		t.Fatal("joining changed other membership or update policy")
	}
	before, _ := os.ReadFile(s.nodePoolPath())
	s.subscriptionUpdater = func(SubscriptionRecord, bool, bool) ([]byte, error) {
		return nil, errors.New("native validation failed")
	}
	if r := patch(`{"id":"vps","action":"pool","poolEnabled":false}`); r.Code != 409 {
		t.Fatalf("failure status = %d", r.Code)
	}
	after, _ := os.ReadFile(s.nodePoolPath())
	loaded, _ = s.loadSubscriptionStore()
	if string(before) != string(after) || !subscriptionInPool(loaded, loaded.Items[0]) || strings.TrimSpace(readText(filepath.Join(s.data, "mihomo", "subscription.url"))) != store.Items[0].URL {
		t.Fatal("failed activation changed prior state")
	}
	if calls != 1 {
		t.Fatalf("successful activation calls = %d", calls)
	}
}

func boolPointer(value bool) *bool { return &value }

func TestPoolUpdateRefreshesOnlyItsCacheBeforeRebuilding(t *testing.T) {
	s, store := poolFixture(t)
	store.PoolMode = true
	store.Items[0].PoolEnabled = boolPointer(true)
	store.Items[1].PoolEnabled = boolPointer(false)
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	var calls []string
	s.subscriptionUpdater = func(item SubscriptionRecord, activate, useCache bool) ([]byte, error) {
		if activate {
			calls = append(calls, "apply:"+item.ID)
		} else {
			calls = append(calls, "cache:"+item.ID)
		}
		return nil, nil
	}
	for _, id := range []string{"airport", "vps"} {
		r := httptest.NewRecorder()
		s.mihomoSubscriptionsV2(r, httptest.NewRequest(http.MethodPatch, "/api/mihomo/subscriptions", strings.NewReader(`{"id":"`+id+`","action":"update"}`)))
		if r.Code != 200 {
			t.Fatalf("update failed: %d %s", r.Code, r.Body.String())
		}
	}
	if strings.Join(calls, ",") != "cache:airport,cache:vps,apply:vps" {
		t.Fatalf("unexpected updater calls: %v", calls)
	}
}

func TestPoolDuplicateSourceNamesHaveDistinctNodes(t *testing.T) {
	s, store := poolFixture(t)
	store.Items[1].Name = store.Items[0].Name
	store.Items[1].PoolEnabled = boolPointer(true)
	writeTestFile(t, s.subscriptionCachePath("airport"), readText(s.subscriptionCachePath("vps")))
	manifest, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	if len(manifest.Nodes) != 2 || manifest.Nodes[0].Name == manifest.Nodes[1].Name {
		t.Fatalf("duplicate pool node names: %#v", manifest.Nodes)
	}
}

func TestPoolRenamePreservesSelectorsByNodeIdentity(t *testing.T) {
	s, store := poolFixture(t)
	old, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	store.Items[0].Name = "新名称"
	next, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	oldRaw, _ := json.Marshal(old)
	var selections []string
	reads := 0
	controller := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPut {
			var body map[string]string
			_ = json.NewDecoder(r.Body).Decode(&body)
			selections = append(selections, body["name"])
			w.WriteHeader(http.StatusNoContent)
			return
		}
		household, antigravity, japan := "家庭RULE", "Antigravity", "AI-日本自动"
		if reads > 0 {
			household, antigravity, japan = poolHouseholdGroup, poolAntigravityGroup, poolJapanAutoGroup
		}
		reads++
		_ = json.NewEncoder(w).Encode(map[string]any{"proxies": map[string]any{
			household:   map[string]any{"type": "Selector", "now": old.Nodes[0].Name, "all": []string{next.Nodes[0].Name}},
			antigravity: map[string]any{"type": "Selector", "now": japan, "all": []string{japan}},
		}})
	}))
	defer controller.Close()
	s.mihomoController = controller.URL
	saved := s.captureNodePoolSelections(oldRaw, next)
	s.restoreNodePoolSelections(saved)
	if saved[poolHouseholdGroup] != next.Nodes[0].Name || saved[poolAntigravityGroup] != poolJapanAutoGroup || len(selections) != 2 {
		t.Fatalf("lost selections: %#v, %#v", saved, selections)
	}
}

func TestDashboardGroupsAreNumberedAndAliasesHidden(t *testing.T) {
	s, store := poolFixture(t)
	manifest, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	var groups []struct {
		Name    string   `yaml:"name"`
		Hidden  bool     `yaml:"hidden"`
		Proxies []string `yaml:"proxies"`
	}
	if err := yaml.Unmarshal([]byte(manifest.GroupsYAML), &groups); err != nil {
		t.Fatal(err)
	}
	visible := []string{}
	aliases := map[string]string{"家庭RULE": poolHouseholdGroup, "AI": poolChatGPTGroup, "Antigravity": poolAntigravityGroup}
	for _, group := range groups {
		if target, ok := aliases[group.Name]; ok {
			if !group.Hidden || len(group.Proxies) != 1 || group.Proxies[0] != target {
				t.Fatalf("invalid compatibility alias: %#v", group)
			}
		}
		if !group.Hidden {
			visible = append(visible, group.Name)
		}
	}
	if len(visible) < 5 || strings.Join(visible[:5], ",") != "主01 家庭,主02 ChatGPT,主03 Antigravity,A 自动测速,B 日本已验证备用" {
		t.Fatalf("incorrect dashboard order: %v", visible)
	}
}

func TestCaptureNumberedSelectionsIgnoresCompatibilityAliases(t *testing.T) {
	controller := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"proxies": map[string]any{
			"家庭RULE":           map[string]any{"type": "Selector", "now": poolHouseholdGroup},
			poolHouseholdGroup: map[string]any{"type": "Selector", "now": "selected-node"},
			"AI":               map[string]any{"type": "Selector", "now": poolChatGPTGroup},
			poolChatGPTGroup:   map[string]any{"type": "Selector", "now": "chatgpt-node"},
		}})
	}))
	defer controller.Close()
	s := &Server{mihomoController: controller.URL}
	data, err := s.getMihomoProxies()
	if err != nil {
		t.Fatal(err)
	}
	if speedTestHouseholdGroup(data) != poolHouseholdGroup {
		t.Fatal("speed test targets the compatibility alias")
	}
	selected := s.captureNodePoolSelections(nil, NodePoolManifest{})
	if selected[poolHouseholdGroup] != "selected-node" || selected[poolChatGPTGroup] != "chatgpt-node" {
		t.Fatalf("aliases overwrote selectors: %v", selected)
	}
}

func TestPoolPolicyLabelsMigrateSelectionsWithoutAliasOverwrite(t *testing.T) {
	s, store := poolFixture(t)
	next, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	controller := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{"proxies": map[string]any{
			"家庭RULE":         map[string]string{"type": "Selector", "now": "01 家庭"},
			"01 家庭":          map[string]string{"type": "Selector", "now": "11 日本"},
			"AI":             map[string]string{"type": "Selector", "now": "02 ChatGPT"},
			"02 ChatGPT":     map[string]string{"type": "Selector", "now": "04 家庭自动"},
			"Antigravity":    map[string]string{"type": "Selector", "now": "03 Antigravity"},
			"03 Antigravity": map[string]string{"type": "Selector", "now": next.Nodes[0].Name},
		}})
	}))
	defer controller.Close()
	s.mihomoController = controller.URL
	selected := s.captureNodePoolSelections(nil, next)
	if len(selected) != 3 || selected[poolHouseholdGroup] != poolRegionGroupName("日本") || selected[poolChatGPTGroup] != poolHouseholdAutoGroup || selected[poolAntigravityGroup] != next.Nodes[0].Name {
		t.Fatalf("policy rename lost a selection or captured an alias: %#v", selected)
	}
}

func TestExcludedAutoUpdateDoesNotReloadPool(t *testing.T) {
	s, store := poolFixture(t)
	store.PoolMode = true
	store.Items[0].PoolEnabled = boolPointer(true)
	store.Items[0].AutoUpdateEnabled = boolPointer(false)
	store.Items[1].PoolEnabled = boolPointer(false)
	store.Items[1].AutoUpdateEnabled = boolPointer(true)
	store.Items[1].UpdatedAt = time.Now().Add(-24 * time.Hour)
	if err := s.saveSubscriptionStore(store); err != nil {
		t.Fatal(err)
	}
	calls := 0
	s.subscriptionUpdater = func(item SubscriptionRecord, activate, useCache bool) ([]byte, error) {
		calls++
		if item.ID != "airport" || activate || useCache {
			t.Fatal("excluded auto-update changed running pool")
		}
		return nil, nil
	}
	updated, err := s.checkAndRunAutoUpdates()
	if err != nil || updated != 1 || calls != 1 {
		t.Fatalf("updated=%d calls=%d err=%v", updated, calls, err)
	}
	loaded, _ := s.loadSubscriptionStore()
	if loaded.Items[1].UpdatedAt.Before(time.Now().Add(-time.Minute)) {
		t.Fatal("auto-update timestamp was not saved")
	}
}
