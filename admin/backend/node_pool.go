package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"

	"gopkg.in/yaml.v3"
)

type PoolNode struct {
	SubscriptionID string `json:"subscriptionId"`
	Source         string `json:"source"`
	OriginalName   string `json:"originalName"`
	Name           string `json:"name"`
	Region         string `json:"region"`
}

type NodePoolManifest struct {
	Version       int        `json:"version"`
	ProvidersYAML string     `json:"providersYaml"`
	GroupsYAML    string     `json:"groupsYaml"`
	Nodes         []PoolNode `json:"nodes"`
}

const (
	poolHouseholdGroup     = "主01 家庭"
	poolChatGPTGroup       = "主02 ChatGPT"
	poolAntigravityGroup   = "主03 Antigravity"
	poolHouseholdAutoGroup = "A 自动测速"
	poolJapanAutoGroup     = "B 日本已验证备用"
)

func poolPolicyGroupName(name string) string {
	switch name {
	case "家庭RULE", "01 家庭":
		return poolHouseholdGroup
	case "AI", "ChatGPT", "02 ChatGPT":
		return poolChatGPTGroup
	case "Antigravity", "03 Antigravity":
		return poolAntigravityGroup
	case "家庭RULE自动", "04 家庭自动":
		return poolHouseholdAutoGroup
	case "AI-日本自动", "05 日本自动":
		return poolJapanAutoGroup
	}
	for i, region := range []string{"日本", "韩国", "香港", "台湾", "新加坡", "美国", "英国", "德国", "其他"} {
		if name == fmt.Sprintf("%02d %s", 11+i, region) || name == "地区 · "+region {
			return poolRegionGroupName(region)
		}
	}
	return name
}

func poolRegionGroupName(region string) string {
	for i, name := range []string{"日本", "韩国", "香港", "台湾", "新加坡", "美国", "英国", "德国", "其他"} {
		if region == name {
			return fmt.Sprintf("%c %s备用", 'C'+i, region)
		}
	}
	return "K 其他备用"
}

func subscriptionInPool(store SubscriptionStore, item SubscriptionRecord) bool {
	if item.PoolEnabled != nil {
		return *item.PoolEnabled
	}
	return item.ID == store.ActiveID
}

func (s *Server) nodePoolPath() string { return filepath.Join(s.data, "mihomo", "node-pool.json") }

func poolNodeName(item SubscriptionRecord, name string) string {
	// The old single-VPS profile used this suffix to enter a Japan-only group.
	// Region groups now use the real transport name instead of that workaround.
	name = strings.TrimSpace(strings.TrimSuffix(name, "(JP-compatible)"))
	return "[" + item.Name + "] " + name
}

var poolRegions = []struct {
	name    string
	pattern *regexp.Regexp
}{
	{"韩国", regexp.MustCompile(`(?i)🇰🇷|韩国|韓國|Korea|(^|[^A-Za-z])KR([^A-Za-z]|$)`)},
	{"日本", regexp.MustCompile(`(?i)🇯🇵|日本|Japan|(^|[^A-Za-z])JP([^A-Za-z]|$)`)},
	{"香港", regexp.MustCompile(`(?i)🇭🇰|香港|Hong[ -]?Kong|(^|[^A-Za-z])HK([^A-Za-z]|$)`)},
	{"台湾", regexp.MustCompile(`(?i)🇹🇼|🇨🇳.*台湾|台湾|台灣|Taiwan|(^|[^A-Za-z])TW([^A-Za-z]|$)`)},
	{"新加坡", regexp.MustCompile(`(?i)🇸🇬|新加坡|Singapore|(^|[^A-Za-z])SG([^A-Za-z]|$)`)},
	{"美国", regexp.MustCompile(`(?i)🇺🇸|美国|美國|United States|(^|[^A-Za-z])US([^A-Za-z]|$)`)},
	{"英国", regexp.MustCompile(`(?i)🇬🇧|英国|英國|United Kingdom|(^|[^A-Za-z])UK([^A-Za-z]|$)`)},
	{"德国", regexp.MustCompile(`(?i)🇩🇪|德国|德國|Germany|(^|[^A-Za-z])DE([^A-Za-z]|$)`)},
}

func poolNodeRegion(name string) string {
	name = strings.TrimSpace(strings.TrimSuffix(name, "(JP-compatible)"))
	for _, region := range poolRegions {
		if region.pattern.MatchString(name) {
			return region.name
		}
	}
	return "其他"
}

func exactPoolFilter(names []string) string {
	quoted := make([]string, len(names))
	for i, name := range names {
		quoted[i] = regexp.QuoteMeta(name)
	}
	return "^(" + strings.Join(quoted, "|") + ")$"
}

// An absent file keeps automatic regional groups. An explicit list lets the
// operator retain existing helpers while new-region nodes remain selectable.
func (s *Server) nodePoolRegionGroups() (map[string]bool, error) {
	raw, err := os.ReadFile(filepath.Join(s.data, "mihomo", "node-pool-region-groups.json"))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, errors.New("无法读取地区辅助分组设置")
	}
	var names []string
	if json.Unmarshal(raw, &names) != nil || names == nil {
		return nil, errors.New("地区辅助分组设置必须为地区名称列表")
	}
	valid := map[string]bool{"其他": true}
	for _, region := range poolRegions {
		valid[region.name] = true
	}
	allowed := map[string]bool{}
	for _, name := range names {
		if !valid[name] {
			return nil, errors.New("地区辅助分组设置包含未知地区")
		}
		allowed[name] = true
	}
	return allowed, nil
}

func (s *Server) buildNodePool(store SubscriptionStore) (NodePoolManifest, error) {
	manifest := NodePoolManifest{Version: 1, Nodes: []PoolNode{}}
	providers := map[string]any{}
	providerNames := []string{}
	regions := map[string][]string{}
	var verified []struct {
		SubscriptionID string `json:"subscriptionId"`
		Name           string `json:"name"`
	}
	if raw, err := os.ReadFile(filepath.Join(s.data, "mihomo", "antigravity-verified-nodes.json")); err == nil {
		if err := json.Unmarshal(raw, &verified); err != nil {
			return manifest, errors.New("Antigravity 已验证节点列表格式错误")
		}
	} else if !os.IsNotExist(err) {
		return manifest, err
	}
	allowed := map[string]bool{}
	for _, node := range verified {
		allowed[node.SubscriptionID+"\x00"+node.Name] = true
	}
	verifiedNames := []string{}
	sourceCounts := map[string]int{}
	for _, item := range store.Items {
		if subscriptionInPool(store, item) {
			sourceCounts[item.Name]++
		}
	}
	for _, item := range store.Items {
		if !subscriptionInPool(store, item) {
			continue
		}
		if !safeSubscriptionIDRegex.MatchString(item.ID) {
			return manifest, errors.New("订阅 ID 无效")
		}
		source := item
		if sourceCounts[item.Name] > 1 {
			source.Name += " · " + item.ID
		}
		if item.CachedURL != item.URL || !fileExistsNonEmpty(s.subscriptionCachePath(item.ID)) {
			return manifest, fmt.Errorf("请先更新订阅“%s”，再加入总池", item.Name)
		}
		nodes, err := parseSubscriptionNodes(s.subscriptionCachePath(item.ID))
		if err != nil {
			return manifest, fmt.Errorf("订阅“%s”节点缓存无效", item.Name)
		}
		usable := []string{}
		for _, node := range nodes {
			if isSubscriptionMetadataNode(node.Name) {
				continue
			}
			name := poolNodeName(source, node.Name)
			region := poolNodeRegion(node.Name)
			usable = append(usable, node.Name)
			manifest.Nodes = append(manifest.Nodes, PoolNode{item.ID, item.Name, node.Name, name, region})
			regions[region] = append(regions[region], name)
			if region == "日本" && allowed[item.ID+"\x00"+node.Name] {
				verifiedNames = append(verifiedNames, name)
			}
		}
		if len(usable) == 0 {
			return manifest, fmt.Errorf("订阅“%s”没有可用节点", item.Name)
		}
		providerName := "pool-" + item.ID
		providerNames = append(providerNames, providerName)
		providers[providerName] = map[string]any{
			"type": "file", "path": "./subscription-cache/" + item.ID + ".yaml",
			"filter":       exactPoolFilter(usable),
			"override":     map[string]any{"additional-prefix": "[" + source.Name + "] ", "proxy-name": []any{map[string]any{"pattern": `\s*\(JP-compatible\)$`, "target": ""}}},
			"health-check": map[string]any{"enable": true, "url": "https://www.gstatic.com/generate_204", "interval": 300, "lazy": true, "timeout": 5000},
		}
	}
	if len(providerNames) == 0 {
		return manifest, errors.New("请至少保留一个订阅加入总池")
	}
	allowedRegions, err := s.nodePoolRegionGroups()
	if err != nil {
		return manifest, err
	}
	regionNames := make([]string, 0, len(regions))
	for region := range regions {
		if allowedRegions != nil && !allowedRegions[region] {
			continue
		}
		regionNames = append(regionNames, region)
	}
	sort.Strings(regionNames)
	groups := []map[string]any{}
	automatic := func(name, kind, filter string) map[string]any {
		group := map[string]any{"name": name, "type": kind, "use": providerNames, "url": "https://www.gstatic.com/generate_204", "interval": 300, "lazy": true, "timeout": 5000}
		if filter != "" {
			group["filter"] = filter
		}
		return group
	}
	householdAuto := automatic(poolHouseholdAutoGroup, "url-test", "")
	householdAuto["tolerance"] = 150
	groups = append(groups, householdAuto)
	choices := []string{poolHouseholdAutoGroup, "DIRECT"}
	for _, region := range regionNames {
		name := poolRegionGroupName(region)
		groups = append(groups, automatic(name, "fallback", exactPoolFilter(regions[region])))
		choices = append(choices, name)
	}
	groups = append(groups, map[string]any{"name": poolHouseholdGroup, "type": "select", "proxies": choices, "use": providerNames})
	groups = append(groups, map[string]any{"name": poolChatGPTGroup, "type": "select", "proxies": choices, "use": providerNames})
	// Local rules, DNS and listener targets retain stable compatibility names.
	// Dashboard clients hide these aliases and control the numbered selectors.
	for _, alias := range []struct{ name, target string }{{"家庭RULE", poolHouseholdGroup}, {"AI", poolChatGPTGroup}, {"Antigravity", poolAntigravityGroup}} {
		groups = append(groups, map[string]any{"name": alias.name, "type": "select", "proxies": []string{alias.target}, "hidden": true})
	}
	if len(verifiedNames) > 0 {
		groups = append(groups, automatic(poolJapanAutoGroup, "fallback", exactPoolFilter(verifiedNames)))
	} else {
		groups = append(groups, map[string]any{"name": poolJapanAutoGroup, "type": "select", "proxies": []string{"REJECT"}})
	}
	ag := map[string]any{"name": poolAntigravityGroup, "type": "select", "proxies": []string{poolJapanAutoGroup}}
	if len(regions["日本"]) > 0 {
		ag["use"] = providerNames
		ag["filter"] = exactPoolFilter(regions["日本"])
	}
	groups = append(groups, ag, map[string]any{"name": "家庭测速", "type": "select", "use": providerNames, "hidden": true})
	sort.Slice(groups, func(i, j int) bool {
		a, b := groups[i]["name"].(string), groups[j]["name"].(string)
		if strings.HasPrefix(a, "主") != strings.HasPrefix(b, "主") {
			return strings.HasPrefix(a, "主")
		}
		return a < b
	})
	providerData, err := yaml.Marshal(providers)
	if err != nil {
		return manifest, err
	}
	groupData, err := yaml.Marshal(groups)
	if err != nil {
		return manifest, err
	}
	manifest.ProvidersYAML, manifest.GroupsYAML = string(providerData), string(groupData)
	return manifest, nil
}

func (s *Server) publicNodePool(store SubscriptionStore) map[string]any {
	if !store.PoolMode {
		return map[string]any{"enabled": false}
	}
	var manifest NodePoolManifest
	raw, err := os.ReadFile(s.nodePoolPath())
	if err != nil || json.Unmarshal(raw, &manifest) != nil || manifest.Version != 1 {
		return map[string]any{"enabled": true, "error": "总池配置暂不可用，请更新已加入的订阅"}
	}
	regions := map[string]int{}
	for _, node := range manifest.Nodes {
		regions[node.Region]++
	}
	return map[string]any{"enabled": true, "nodeCount": len(manifest.Nodes), "regions": regions, "nodes": manifest.Nodes}
}

func (s *Server) applyNodePool(previous, next SubscriptionStore) error {
	manifest, err := s.buildNodePool(next)
	if err != nil {
		return err
	}
	var anchor *SubscriptionRecord
	for i := range next.Items {
		if subscriptionInPool(next, next.Items[i]) && (anchor == nil || next.Items[i].ID == next.ActiveID) {
			anchor = &next.Items[i]
		}
	}
	if anchor == nil {
		return errors.New("总池没有有效订阅")
	}
	next.ActiveID, next.PoolMode = anchor.ID, true
	encoded, err := json.MarshalIndent(manifest, "", "  ")
	if err != nil {
		return err
	}
	path := s.nodePoolPath()
	oldManifest, oldErr := os.ReadFile(path)
	if oldErr != nil && !os.IsNotExist(oldErr) {
		return oldErr
	}
	selections := s.captureNodePoolSelections(oldManifest, manifest)
	previousURL := strings.TrimSpace(readText(filepath.Join(s.data, "mihomo", "subscription.url")))
	restore := func() {
		if oldErr == nil {
			_ = os.WriteFile(path, oldManifest, 0600)
		} else {
			_ = os.Remove(path)
		}
		_ = s.writeActiveSubscriptionURL(previousURL)
	}
	tmp := path + ".pending"
	if err := os.WriteFile(tmp, encoded, 0600); err != nil {
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	if err := s.writeActiveSubscriptionURL(anchor.URL); err != nil {
		restore()
		return err
	}
	if _, err := s.runSubscriptionUpdater(*anchor, true, true); err != nil {
		restore()
		return errors.New("总池配置校验或加载失败，原配置已保留")
	}
	if err := s.saveSubscriptionStore(next); err != nil {
		restore()
		for _, item := range previous.Items {
			if item.ID == previous.ActiveID {
				_, _ = s.runSubscriptionUpdater(item, true, true)
				break
			}
		}
		return errors.New("保存总池设置失败，已恢复原设置")
	}
	s.restoreNodePoolSelections(selections)
	return nil
}

// Match by source ID and original node name so a subscription rename does not
// reset a user's selections. Group selections are retained when still valid.
func (s *Server) captureNodePoolSelections(oldRaw []byte, next NodePoolManifest) map[string]string {
	selected := map[string]string{}
	var old NodePoolManifest
	_ = json.Unmarshal(oldRaw, &old)
	nextNames := map[string]string{}
	originalNames := map[string][]string{}
	for _, node := range next.Nodes {
		nextNames[node.SubscriptionID+"\x00"+node.OriginalName] = node.Name
		originalNames[node.OriginalName] = append(originalNames[node.OriginalName], node.Name)
	}
	renames := map[string]string{}
	if len(old.Nodes) == 0 {
		for original, names := range originalNames {
			if len(names) == 1 {
				renames[original] = names[0]
			}
		}
	}
	for _, node := range old.Nodes {
		if name := nextNames[node.SubscriptionID+"\x00"+node.OriginalName]; name != "" {
			renames[node.Name] = name
		}
	}
	data, err := s.getMihomoProxies()
	if err != nil {
		return selected
	}
	for group, proxy := range data.Proxies {
		if proxy.Type != "Selector" {
			continue
		}
		renamedGroup := poolPolicyGroupName(group)
		if _, exists := data.Proxies[renamedGroup]; renamedGroup != group && exists {
			continue
		}
		// Compatibility aliases point at a policy selector, not its actual
		// selection. Do not let them overwrite a legacy selector during migration.
		if group != renamedGroup && poolPolicyGroupName(proxy.Now) == renamedGroup {
			continue
		}
		name := proxy.Now
		if renamed := renames[name]; renamed != "" {
			name = renamed
		} else {
			name = poolPolicyGroupName(name)
		}
		selected[renamedGroup] = name
	}
	return selected
}

func (s *Server) restoreNodePoolSelections(selected map[string]string) {
	if len(selected) == 0 {
		return
	}
	data, err := s.getMihomoProxies()
	if err != nil {
		return
	}
	for group, name := range selected {
		for _, candidate := range data.Proxies[group].All {
			if candidate == name {
				if err := s.mihomoRequest("PUT", "/proxies/"+url.PathEscape(group), map[string]string{"name": name}, nil); err != nil {
					log.Printf("node pool: could not restore selection for group %s", group)
				}
				break
			}
		}
	}
}

// poolGroupVisible keeps region helper/compatibility groups in the selector
// choices without presenting them as additional routing policies in the UI.
func poolGroupVisible(name string, pool bool) bool {
	if !pool {
		return true
	}
	if name == "AI" || name == "家庭RULE" || name == "Antigravity" || strings.HasPrefix(name, "地区 · ") {
		return false
	}
	for _, region := range poolRegions {
		if name == poolRegionGroupName(region.name) {
			return false
		}
	}
	return name != poolRegionGroupName("其他")
}

func copySubscriptionStore(store SubscriptionStore) SubscriptionStore {
	store.Items = append([]SubscriptionRecord(nil), store.Items...)
	return store
}
