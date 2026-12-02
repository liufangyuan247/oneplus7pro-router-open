package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// Opt-in export for native Mihomo validation against a private local snapshot.
func TestExportPrivateNodePoolCandidate(t *testing.T) {
	dir := os.Getenv("NODE_POOL_PRIVATE_SNAPSHOT")
	if dir == "" {
		t.Skip("private snapshot not requested")
	}
	s := &Server{data: dir}
	raw, err := os.ReadFile(filepath.Join(dir, "mihomo", "subscriptions.json"))
	if err != nil {
		t.Fatal("snapshot missing")
	}
	var store SubscriptionStore
	if json.Unmarshal(raw, &store) != nil {
		t.Fatal("invalid snapshot")
	}
	manifest, err := s.buildNodePool(store)
	if err != nil {
		t.Fatal(err)
	}
	data, _ := json.MarshalIndent(manifest, "", "  ")
	if err := os.WriteFile(filepath.Join(dir, "mihomo", "node-pool.json"), data, 0600); err != nil {
		t.Fatal(err)
	}
	t.Logf("candidate ready: %d nodes", len(manifest.Nodes))
}
