package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"time"
)

const tailscaleStablePackagesURL = "https://pkgs.tailscale.com/stable/?mode=json"

var tailscaleStableVersion = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+$`)

// Match the Root updater's source and architecture. GitHub may publish a release
// before the stable ARM64 package is available (or for another platform only).
func fetchTailscaleStableRelease() (string, error) {
	req, err := http.NewRequest(http.MethodGet, tailscaleStablePackagesURL, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("User-Agent", "OnePlus-Router-Admin")
	resp, err := getUpdateHTTPClient(10 * time.Second).Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("Tailscale 稳定版下载源返回 HTTP %d", resp.StatusCode)
	}
	if resp.Request.URL.Scheme != "https" || resp.Request.URL.Hostname() != "pkgs.tailscale.com" {
		return "", fmt.Errorf("拒绝非官方 HTTPS 更新元数据重定向")
	}
	return parseTailscaleStableRelease(resp.Body)
}

func parseTailscaleStableRelease(reader io.Reader) (string, error) {
	const limit = 2 * 1024 * 1024
	body, err := io.ReadAll(io.LimitReader(reader, limit+1))
	if err != nil {
		return "", err
	}
	if len(body) > limit {
		return "", fmt.Errorf("Tailscale 更新元数据超出大小限制")
	}
	var data struct {
		Version  string            `json:"Version"`
		Tarballs map[string]string `json:"Tarballs"`
	}
	if err := json.Unmarshal(body, &data); err != nil {
		return "", err
	}
	if !tailscaleStableVersion.MatchString(data.Version) {
		return "", fmt.Errorf("Tailscale 官方稳定版版本号无效")
	}
	if data.Tarballs["arm64"] != "tailscale_"+data.Version+"_arm64.tgz" {
		return "", fmt.Errorf("Tailscale 官方 ARM64 更新包尚未就绪")
	}
	return "v" + data.Version, nil
}
