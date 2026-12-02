package main

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

const poolRelayID = "pool"
const poolRelayName = "统一节点池"
const poolRelayCompanyDNSPolicy = "+.sankuai.com"
const poolRelayCompanyDirectRule = "DOMAIN-SUFFIX,sankuai.com,DIRECT"

type relayPolicyGroup struct {
	Name    string         `yaml:"name"`
	Type    string         `yaml:"type"`
	Proxies []string       `yaml:"proxies,omitempty"`
	Use     []string       `yaml:"use,omitempty"`
	Filter  string         `yaml:"filter,omitempty"`
	Options map[string]any `yaml:",inline"`
}

type poolRelayDocument struct {
	Proxies []map[string]any   `yaml:"proxies"`
	Groups  []relayPolicyGroup `yaml:"proxy-groups"`
	Rules   []string           `yaml:"rules"`
	DNS     map[string]any     `yaml:"dns"`
	Options map[string]any     `yaml:",inline"`
}

// yaml.v3 sorts map keys. Explicitly put the corporate policy before GeoSite
// and all other DNS policies in the serialized subscription.
func (doc poolRelayDocument) MarshalYAML() (any, error) {
	type plainPoolRelayDocument poolRelayDocument
	var node yaml.Node
	if err := node.Encode(plainPoolRelayDocument(doc)); err != nil {
		return nil, err
	}
	policy := poolRelayYAMLMappingValue(poolRelayYAMLMappingValue(&node, "dns"), "nameserver-policy")
	if policy != nil && policy.Kind == yaml.MappingNode {
		for i := 0; i+1 < len(policy.Content); i += 2 {
			if policy.Content[i].Value == poolRelayCompanyDNSPolicy {
				first := []*yaml.Node{policy.Content[i], policy.Content[i+1]}
				first = append(first, policy.Content[:i]...)
				policy.Content = append(first, policy.Content[i+2:]...)
				break
			}
		}
	}
	return &node, nil
}

func poolRelayYAMLMappingValue(node *yaml.Node, key string) *yaml.Node {
	if node == nil || node.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(node.Content); i += 2 {
		if node.Content[i].Value == key {
			return node.Content[i+1]
		}
	}
	return nil
}

// Export the applied local pool, never an upstream provider's policy or the
// router's server configuration. Flatten file providers so the result can be
// imported independently by another Mihomo client.
// Caller holds subscriptionMu to read a consistent manifest/cache snapshot.
func (s *Server) poolRelayConfig(store SubscriptionStore) (*poolRelayDocument, error) {
	if !store.PoolMode {
		return nil, errors.New("请先启用统一节点池")
	}
	var manifest NodePoolManifest
	raw, err := os.ReadFile(s.nodePoolPath())
	if err != nil || json.Unmarshal(raw, &manifest) != nil || manifest.Version != 1 || len(manifest.Nodes) == 0 {
		return nil, errors.New("总池配置不可用，请先更新已加入的订阅")
	}
	raw, err = relayConfig(filepath.Join(s.data, "mihomo", "config.yaml"))
	if err != nil {
		return nil, errors.New("本地分流配置不可用")
	}
	var local poolRelayDocument
	if yaml.Unmarshal(raw, &local) != nil || len(local.Rules) == 0 || len(local.Groups) == 0 || len(local.DNS) == 0 {
		return nil, errors.New("本地分组、分流或 DNS 配置不完整")
	}
	// The router's managed rules are inline. Refuse unsupported dependencies
	// rather than returning a profile with dangling local file references.
	if providers, ok := local.Options["rule-providers"].(map[string]any); ok && len(providers) > 0 {
		return nil, errors.New("本地规则含外部规则集，暂不能打包")
	}
	joined := map[string]bool{}
	for _, item := range store.Items {
		if subscriptionInPool(store, item) {
			joined[item.ID] = true
		}
	}
	caches := map[string]map[string]map[string]any{}
	providerNodes := map[string][]string{}
	doc := &poolRelayDocument{Groups: local.Groups, Rules: local.Rules, DNS: local.DNS}
	known := map[string]bool{"DIRECT": true, "REJECT": true, "REJECT-DROP": true, "PASS": true, "COMPATIBLE": true}
	for _, node := range manifest.Nodes {
		if !joined[node.SubscriptionID] || !safeSubscriptionIDRegex.MatchString(node.SubscriptionID) || node.Name == "" || known[node.Name] {
			return nil, errors.New("总池清单与订阅来源不一致")
		}
		if caches[node.SubscriptionID] == nil {
			cache, err := relayConfig(s.subscriptionCachePath(node.SubscriptionID))
			if err != nil {
				return nil, errors.New("总池节点缓存不可用，未请求订阅源")
			}
			var source struct {
				Proxies []map[string]any `yaml:"proxies"`
			}
			if yaml.Unmarshal(cache, &source) != nil {
				return nil, errors.New("总池节点缓存格式错误")
			}
			caches[node.SubscriptionID] = map[string]map[string]any{}
			for _, proxy := range source.Proxies {
				name := scalarText(proxy["name"])
				if caches[node.SubscriptionID][name] != nil {
					return nil, errors.New("来源包含重复节点名，无法打包")
				}
				caches[node.SubscriptionID][name] = proxy
			}
		}
		proxy := caches[node.SubscriptionID][node.OriginalName]
		if proxy == nil || isSubscriptionMetadataNode(node.OriginalName) {
			return nil, errors.New("总池节点与本地缓存不一致，请先更新订阅")
		}
		proxy["name"] = node.Name
		delete(proxy, "interface-name")
		delete(proxy, "routing-mark")
		doc.Proxies = append(doc.Proxies, proxy)
		provider := "pool-" + node.SubscriptionID
		providerNodes[provider] = append(providerNodes[provider], node.Name)
		known[node.Name] = true
	}
	for i := range doc.Groups {
		group := &doc.Groups[i]
		if group.Name == "" || known[group.Name] {
			return nil, errors.New("本地分组名称重复")
		}
		known[group.Name] = true
		var filter *regexp.Regexp
		if group.Filter != "" {
			filter, err = regexp.Compile(group.Filter)
			if err != nil {
				return nil, errors.New("本地分组筛选条件无效")
			}
		}
		seen := map[string]bool{}
		for _, name := range group.Proxies {
			seen[name] = true
		}
		for _, provider := range group.Use {
			nodes, ok := providerNodes[provider]
			if !ok {
				return nil, errors.New("分组引用了总池之外的订阅")
			}
			for _, name := range nodes {
				if !seen[name] && (filter == nil || filter.MatchString(name)) {
					group.Proxies = append(group.Proxies, name)
					seen[name] = true
				}
			}
		}
		group.Use, group.Filter = nil, ""
		delete(group.Options, "include-all")
		delete(group.Options, "include-all-providers")
		delete(group.Options, "include-all-proxies")
		if len(group.Proxies) == 0 {
			return nil, errors.New("本地分组没有可用节点")
		}
	}
	for _, group := range doc.Groups {
		for _, name := range group.Proxies {
			if !known[name] {
				return nil, errors.New("本地分组引用了不存在的节点")
			}
		}
	}
	// Preserve routing/DNS semantics while leaving client ports, TUN routing,
	// controller credentials and Android-specific bindings on this router.
	delete(doc.DNS, "listen")
	// Client overrides may send private domains to system/corporate DNS. DIRECT
	// resolution must honor that policy instead of bypassing it via public DNS.
	doc.DNS["direct-nameserver-follow-policy"] = true
	policies, ok := doc.DNS["nameserver-policy"].(map[string]any)
	if !ok && doc.DNS["nameserver-policy"] != nil {
		return nil, errors.New("本地 DNS 分流策略格式无效")
	}
	if policies == nil {
		policies = map[string]any{}
		doc.DNS["nameserver-policy"] = policies
	}
	policies[poolRelayCompanyDNSPolicy] = "system"
	rules := []string{poolRelayCompanyDirectRule}
	for _, rule := range doc.Rules {
		if strings.TrimSpace(rule) != poolRelayCompanyDirectRule {
			rules = append(rules, rule)
		}
	}
	doc.Rules = rules
	doc.Options = map[string]any{
		"mode": "rule", "mixed-port": 7890, "allow-lan": false,
		"bind-address": "127.0.0.1", "ipv6": false,
		"profile": map[string]any{"store-selected": true, "store-fake-ip": true},
	}
	for _, key := range []string{"log-level", "unified-delay", "tcp-concurrent", "sniffer", "geodata-mode", "geodata-loader", "geo-auto-update", "geo-update-interval", "geox-url", "global-client-fingerprint"} {
		if value, ok := local.Options[key]; ok {
			doc.Options[key] = value
		}
	}
	portablePoolRelayPolicy(doc)
	return doc, nil
}

// Router-only compatibility names should not become another set of selectors
// in portable clients. Route rules and DNS directly to the visible groups.
func portablePoolRelayPolicy(doc *poolRelayDocument) {
	aliases := map[string]string{}
	for _, group := range doc.Groups {
		target := map[string]string{"家庭RULE": poolHouseholdGroup, "AI": poolChatGPTGroup, "Antigravity": poolAntigravityGroup}[group.Name]
		if target != "" && strings.EqualFold(group.Type, "select") && len(group.Proxies) == 1 && group.Proxies[0] == target {
			aliases[group.Name] = target
		}
	}
	groups := make([]relayPolicyGroup, 0, len(doc.Groups))
	for _, group := range doc.Groups {
		if aliases[group.Name] != "" {
			continue
		}
		for i, name := range group.Proxies {
			if target := aliases[name]; target != "" {
				group.Proxies[i] = target
			}
		}
		groups = append(groups, group)
	}
	doc.Groups = groups
	for i, rule := range doc.Rules {
		parts := strings.Split(rule, ",")
		index := len(parts) - 1
		if strings.TrimSpace(parts[index]) == "no-resolve" {
			index--
		}
		if index > 0 {
			if target := aliases[strings.TrimSpace(parts[index])]; target != "" {
				parts[index] = target
				doc.Rules[i] = strings.Join(parts, ",")
			}
		}
	}
	var rewriteDNS func(any) any
	rewriteDNS = func(value any) any {
		switch item := value.(type) {
		case string:
			if index := strings.LastIndex(item, "#"); index >= 0 {
				fragment := strings.SplitN(item[index+1:], "&", 2)
				if target := aliases[fragment[0]]; target != "" {
					fragment[0] = target
					return item[:index+1] + strings.Join(fragment, "&")
				}
			}
		case []any:
			for i := range item {
				item[i] = rewriteDNS(item[i])
			}
		case map[string]any:
			for key, child := range item {
				item[key] = rewriteDNS(child)
			}
		}
		return value
	}
	rewriteDNS(doc.DNS)
}

// New clients start with the router's current selector choices. Fetching the
// local controller is optional and occurs outside the subscription lock.
func (s *Server) preferPoolRelaySelections(ctx context.Context, doc *poolRelayDocument) {
	var data mihomoProxiesData
	if s.mihomoRequestWithTimeout(ctx, "GET", "/proxies", nil, &data, 2*time.Second, 8<<20) != nil {
		return
	}
	for i := range doc.Groups {
		group := &doc.Groups[i]
		if !strings.EqualFold(group.Type, "select") {
			continue
		}
		now := data.Proxies[group.Name].Now
		for index, name := range group.Proxies {
			if name == now {
				copy(group.Proxies[1:index+1], group.Proxies[:index])
				group.Proxies[0] = name
				break
			}
		}
	}
}
