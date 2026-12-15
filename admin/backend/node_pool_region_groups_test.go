package main

import (
	"path/filepath"
	"testing"

	"gopkg.in/yaml.v3"
)

func TestNodePoolRegionGroupsRetainNewNodesWithoutNewHelper(t *testing.T) {
	for _, tc := range []struct {
		name, setting string
		wantUSGroup   bool
	}{
		{"default", "", true},
		{"existing regions", `["日本","韩国"]`, false},
		{"manual only", `[]`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, store := poolFixture(t)
			writeTestFile(t, s.subscriptionCachePath("vps"), readText(s.subscriptionCachePath("vps"))+"  - {name: US-LosAngeles-VPS, type: vless, server: us.example, port: 443}\n")
			if tc.setting != "" {
				writeTestFile(t, filepath.Join(s.data, "mihomo", "node-pool-region-groups.json"), tc.setting)
			}
			manifest, err := s.buildNodePool(store)
			if err != nil {
				t.Fatal(err)
			}
			foundNode := false
			for _, node := range manifest.Nodes {
				if node.OriginalName == "US-LosAngeles-VPS" && node.Region == "美国" {
					foundNode = true
				}
			}
			if !foundNode {
				t.Fatal("region preferences removed the new node or changed its region")
			}
			var groups []struct {
				Name    string   `yaml:"name"`
				Use     []string `yaml:"use"`
				Proxies []string `yaml:"proxies"`
			}
			if err := yaml.Unmarshal([]byte(manifest.GroupsYAML), &groups); err != nil {
				t.Fatal(err)
			}
			hasUSGroup := false
			selectors := 0
			for _, group := range groups {
				if group.Name == poolRegionGroupName("美国") {
					hasUSGroup = true
				}
				if group.Name == poolHouseholdGroup || group.Name == poolChatGPTGroup {
					selectors++
					if len(group.Use) != 1 || group.Use[0] != "pool-vps" {
						t.Fatal("new node provider unavailable for manual selection")
					}
					for _, choice := range group.Proxies {
						if !tc.wantUSGroup && choice == poolRegionGroupName("美国") {
							t.Fatal("selector references an omitted helper")
						}
					}
				}
			}
			if hasUSGroup != tc.wantUSGroup || selectors != 2 {
				t.Fatalf("US helper=%v, main selectors=%d", hasUSGroup, selectors)
			}
		})
	}
}

func TestNodePoolRegionGroupsRejectInvalidSettings(t *testing.T) {
	for _, raw := range []string{`null`, `{}`, `["日本",123]`, `["unknown"]`, `[`} {
		t.Run(raw, func(t *testing.T) {
			s, store := poolFixture(t)
			writeTestFile(t, filepath.Join(s.data, "mihomo", "node-pool-region-groups.json"), raw)
			if _, err := s.buildNodePool(store); err == nil {
				t.Fatal("invalid regional helper settings accepted")
			}
		})
	}
}
