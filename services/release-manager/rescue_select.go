package main

import (
	"fmt"
	"os"
	"path/filepath"
)

func rescueSlot(root, name string) (string, error) {
	for _, label := range []string{"previous", "baseline"} {
		value, err := os.Readlink(filepath.Join(root, name, label))
		if err != nil {
			continue
		}
		id := filepath.Base(value)
		if filepath.Clean(value) != filepath.Join("releases", id) {
			continue
		}
		if validSlot(root, name, id) == nil {
			return id, nil
		}
	}
	return "", fmt.Errorf("no verified rescue slot; no changes made")
}
