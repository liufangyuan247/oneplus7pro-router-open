//go:build android

package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type nativeRecoveryRuntime struct{ root, services, home, proc string }

func (r nativeRecoveryRuntime) procRoot() string {
	if r.proc != "" {
		return r.proc
	}
	return "/proc"
}

func (r nativeRecoveryRuntime) Available(name string) bool {
	file, err := openRunitControl(r.services, name)
	if err != nil {
		return false
	}
	file.Close()
	return true
}

func (r nativeRecoveryRuntime) pid(name string) (uint32, error) {
	if !allowedRecoveryService(name) {
		return 0, fmt.Errorf("unsupported service")
	}
	status, err := os.ReadFile(filepath.Join(r.services, name, "supervise/status"))
	if err != nil || len(status) < 20 || status[19] != 1 {
		return 0, fmt.Errorf("service supervisor has no running process")
	}
	pid := binary.LittleEndian.Uint32(status[12:16])
	var path string
	switch name {
	case "mihomo":
		path = filepath.Join(r.home, "router-data/mihomo/supervised-core.pid")
	case "samba":
		path = "/data/adb/router-samba/supervised.pid"
	}
	if path != "" {
		raw, err := os.ReadFile(path)
		if err != nil {
			return 0, fmt.Errorf("supervised core PID unavailable")
		}
		value, err := strconv.ParseUint(strings.TrimSpace(string(raw)), 10, 32)
		if err != nil {
			return 0, fmt.Errorf("supervised core PID invalid")
		}
		pid = uint32(value)
	}
	if pid <= 1 {
		return 0, fmt.Errorf("invalid service PID")
	}
	return pid, nil
}

func (r nativeRecoveryRuntime) selectedManifest(name, id string) (recoveryManifest, error) {
	var manifest recoveryManifest
	if !allowedRecoveryService(name) || !releaseID.MatchString(id) {
		return manifest, fmt.Errorf("invalid service release")
	}
	raw, err := os.ReadFile(filepath.Join(r.root, name, "releases", id, "manifest.json"))
	if err == nil {
		err = json.Unmarshal(raw, &manifest)
	}
	if err != nil {
		return manifest, err
	}
	if manifest.ID != id || manifest.Service != name || !filepath.IsLocal(manifest.Binary) || manifest.Files[manifest.Binary] == "" {
		return manifest, fmt.Errorf("invalid selected executable")
	}
	return manifest, nil
}

func (r nativeRecoveryRuntime) Matches(name, id string) error {
	manifest, err := r.selectedManifest(name, id)
	if err != nil {
		return err
	}
	pid, err := r.pid(name)
	if err != nil {
		return err
	}
	actual, err := os.Stat(filepath.Join(r.procRoot(), strconv.FormatUint(uint64(pid), 10), "exe"))
	if err != nil {
		return fmt.Errorf("running executable unavailable")
	}
	expected, err := os.Stat(filepath.Join(r.root, name, "releases", id, manifest.Binary))
	if err != nil {
		return err
	}
	if !os.SameFile(actual, expected) {
		return fmt.Errorf("running process is not the selected release")
	}
	return nil
}

func (r nativeRecoveryRuntime) privateMappings(name, id string) error {
	manifest, err := r.selectedManifest(name, id)
	if err != nil {
		return err
	}
	pid, err := r.pid(name)
	if err != nil {
		return err
	}
	process := filepath.Join(r.procRoot(), strconv.FormatUint(uint64(pid), 10))
	raw, err := os.ReadFile(filepath.Join(process, "maps"))
	if err != nil {
		return fmt.Errorf("running library mappings unavailable")
	}
	for _, line := range strings.Split(string(raw), "\n") {
		fields := strings.Fields(line)
		if len(fields) < 6 {
			continue
		}
		path := fields[5]
		if !strings.HasPrefix(path, base+"/lib/") {
			continue
		}
		// Namespace-mounted private modules can retain a PREFIX display path.
		// Compare the actual mapped inode, not just its apparent pathname.
		actual, err := os.Stat(filepath.Join(process, "map_files", fields[0]))
		if err != nil {
			actual, err = os.Stat(filepath.Join(process, "root", strings.TrimPrefix(path, "/")))
		}
		if err != nil {
			return fmt.Errorf("mapped runtime library cannot be verified")
		}
		matched := false
		for relative := range manifest.Files {
			if filepath.Base(relative) != filepath.Base(path) {
				continue
			}
			candidate, err := os.Stat(filepath.Join(r.root, name, "releases", id, filepath.FromSlash(relative)))
			if err == nil && os.SameFile(actual, candidate) {
				matched = true
				break
			}
		}
		if !matched {
			return fmt.Errorf("running process still loads a shared base library: %s", filepath.Base(path))
		}
	}
	return nil
}

func recoveryHTTPClient() *http.Client {
	return &http.Client{Timeout: 1200 * time.Millisecond, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}, CheckRedirect: func(req *http.Request, via []*http.Request) error { return http.ErrUseLastResponse }}
}

func recoveryHTTP(client *http.Client, method, url string, body []byte, accepted ...int) ([]byte, http.Header, error) {
	request, err := http.NewRequest(method, url, bytes.NewReader(body))
	if err != nil {
		return nil, nil, err
	}
	if body != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	response, err := client.Do(request)
	if err != nil {
		return nil, nil, fmt.Errorf("readiness endpoint unavailable")
	}
	defer response.Body.Close()
	valid := false
	for _, status := range accepted {
		if response.StatusCode == status {
			valid = true
			break
		}
	}
	if !valid {
		return nil, nil, fmt.Errorf("readiness endpoint returned HTTP %d", response.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(response.Body, 65536))
	if err != nil {
		return nil, nil, fmt.Errorf("readiness response incomplete")
	}
	return raw, response.Header, nil
}

func (r nativeRecoveryRuntime) rcloneIdle() error {
	started := time.Now()
	client := recoveryHTTPClient()
	raw, header, err := recoveryHTTP(client, "POST", "http://127.0.0.1:5572/job/list", []byte("{}"), 200)
	if err != nil {
		return fmt.Errorf("cannot verify Rclone tasks; service was not stopped")
	}
	var jobs struct {
		JobIDs     []int64 `json:"jobids"`
		RunningIDs []int64 `json:"runningIds"`
	}
	if json.Unmarshal(raw, &jobs) != nil {
		return fmt.Errorf("cannot decode Rclone tasks")
	}
	ids := jobs.JobIDs
	if jobs.RunningIDs != nil {
		ids = jobs.RunningIDs
	}
	if len(ids) > 100 {
		return fmt.Errorf("Rclone has too many task records to verify safely")
	}
	for _, id := range ids {
		if time.Since(started) > 5*time.Second {
			return fmt.Errorf("Rclone task verification exceeded its budget; service was not stopped")
		}
		if strconv.FormatInt(id, 10) == header.Get("X-Rclone-Jobid") {
			continue
		}
		body, _ := json.Marshal(map[string]int64{"jobid": id})
		raw, _, err = recoveryHTTP(client, "POST", "http://127.0.0.1:5572/job/status", body, 200, 500)
		if err != nil {
			return fmt.Errorf("cannot verify Rclone task state")
		}
		var job struct {
			Finished bool   `json:"finished"`
			Error    string `json:"error"`
		}
		if json.Unmarshal(raw, &job) != nil {
			return fmt.Errorf("cannot decode Rclone task state")
		}
		if strings.Contains(strings.ToLower(job.Error), "job not found") {
			continue
		}
		if !job.Finished {
			return fmt.Errorf("Rclone has an unfinished task; service was not stopped")
		}
	}
	raw, _, err = recoveryHTTP(client, "POST", "http://127.0.0.1:5572/core/stats", []byte("{}"), 200)
	if err != nil {
		return fmt.Errorf("cannot verify Rclone transfers")
	}
	var stats struct {
		Transferring []any `json:"transferring"`
		Checking     []any `json:"checking"`
	}
	if json.Unmarshal(raw, &stats) != nil {
		return fmt.Errorf("cannot decode Rclone transfers")
	}
	if len(stats.Transferring) > 0 || len(stats.Checking) > 0 {
		return fmt.Errorf("Rclone is transferring or checking files; service was not stopped")
	}
	return nil
}

func (r nativeRecoveryRuntime) Stop(name string) error {
	if !allowedRecoveryService(name) {
		return fmt.Errorf("unsupported service")
	}
	if name == "studioos-updater" {
		return r.stopIdleUpdater()
	}
	if name == "rclone" {
		if err := r.rcloneIdle(); err != nil {
			return err
		}
	}
	if err := runitControl(r.services, name, "d"); err != nil {
		return err
	}
	deadline := time.Now().Add(45 * time.Second)
	for {
		status, err := os.ReadFile(filepath.Join(r.services, name, "supervise/status"))
		if err == nil && len(status) >= 20 && status[19] == 0 {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("service did not stop; selected pointer was preserved")
		}
		time.Sleep(200 * time.Millisecond)
	}
}

func (r nativeRecoveryRuntime) Resume(name string) error {
	if !allowedRecoveryService(name) {
		return fmt.Errorf("unsupported service")
	}
	return runitControl(r.services, name, "u")
}

func (r nativeRecoveryRuntime) Ready(name, id string) error {
	if err := r.Matches(name, id); err != nil {
		return err
	}
	if err := r.privateMappings(name, id); err != nil {
		return err
	}
	return r.endpointReady(name)
}

func (r nativeRecoveryRuntime) endpointReady(name string) error {
	client := recoveryHTTPClient()
	var raw []byte
	var err error
	switch name {
	case "rclone":
		raw, _, err = recoveryHTTP(client, "POST", "http://127.0.0.1:5572/core/version", []byte("{}"), 200)
		if err == nil {
			var version struct {
				Version string `json:"version"`
			}
			if json.Unmarshal(raw, &version) != nil || version.Version == "" {
				err = fmt.Errorf("Rclone version endpoint is invalid")
			}
		}
	case "qbittorrent":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:8080/api/v2/app/version", nil, 200, 401, 403)
	case "openlist":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:5244/ping", nil, 200)
	case "mihomo":
		raw, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:9090/mihomo-api/version", nil, 200)
		if err == nil {
			var version struct {
				Version string `json:"version"`
			}
			if json.Unmarshal(raw, &version) != nil || version.Version == "" {
				err = fmt.Errorf("Mihomo version endpoint is invalid")
			}
		}
	case "cpa":
		raw, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:8317/", nil, 200)
		if err == nil && !bytes.Contains(raw, []byte("CLI Proxy API")) {
			err = fmt.Errorf("CPA readiness response is invalid")
		}
	case "cpa-usage-keeper":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:8320/readyz", nil, 200)
	case "caddy":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:6880/", nil, 200, 301, 302, 401, 403)
	case "adguardhome":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:3001/control/status", nil, 200, 401, 403)
		if err == nil {
			err = r.adguardDNSReady()
		}
	case "router-admin":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:9090/api/health", nil, 200)
	case "pairdrop":
		_, _, err = recoveryHTTP(client, "GET", "http://127.0.0.1:3000/", nil, 200)
	case "studioos-updater":
		err = r.updaterReady()
	case "searxng":
		endpoint, e := r.searxngHealthEndpoint()
		if e != nil {
			return e
		}
		_, _, err = recoveryHTTP(client, "GET", endpoint, nil, 200)
	case "browser-mcp":
		socket := filepath.Join(r.home, "router-apps/browser-mcp/state/browser.sock")
		client.Transport = &http.Transport{Proxy: nil, DisableKeepAlives: true, DialContext: func(ctx context.Context, network, address string) (net.Conn, error) {
			return (&net.Dialer{Timeout: time.Second}).DialContext(ctx, "unix", socket)
		}}
		body := []byte(`{"jsonrpc":"2.0","id":"release-recovery","method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"router-release-recovery","version":"1"}}}`)
		raw, _, err = recoveryHTTP(client, "POST", "http://localhost/mcp", body, 200)
		if err == nil {
			var result struct {
				Result struct {
					Server struct {
						Name    string `json:"name"`
						Version string `json:"version"`
					} `json:"serverInfo"`
				} `json:"result"`
			}
			if json.Unmarshal(raw, &result) != nil || result.Result.Server.Name != "browser-mcp" || result.Result.Server.Version == "" {
				err = fmt.Errorf("Browser MCP initialization result is invalid")
			}
		}
	case "aria2":
		secret := ""
		configuration, e := os.ReadFile(filepath.Join(r.home, "router-data/aria2/aria2.conf"))
		if e != nil {
			return fmt.Errorf("Aria2 configuration unavailable")
		}
		for _, line := range strings.Split(string(configuration), "\n") {
			if strings.HasPrefix(line, "rpc-secret=") {
				secret = strings.TrimSpace(strings.TrimPrefix(line, "rpc-secret="))
				break
			}
		}
		params := []string{}
		if secret != "" {
			params = append(params, "token:"+secret)
		}
		body, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": "release-recovery", "method": "aria2.getVersion", "params": params})
		raw, _, err = recoveryHTTP(client, "POST", "http://127.0.0.1:6800/jsonrpc", body, 200)
		if err == nil {
			var result struct {
				Result struct {
					Version string `json:"version"`
				} `json:"result"`
			}
			if json.Unmarshal(raw, &result) != nil || result.Result.Version == "" {
				err = fmt.Errorf("Aria2 RPC version check failed")
			}
		}
	case "samba":
		err = smbNegotiateReady("127.0.0.1:445")
	default:
		err = fmt.Errorf("unsupported readiness service")
	}
	return err
}

// Negotiation proves that the SMB protocol worker is responsive, without a
// login attempt, mounted share, or any file-system operation on a user share.
func smbNegotiateReady(address string) error {
	connection, err := net.DialTimeout("tcp", address, 1200*time.Millisecond)
	if err != nil {
		return fmt.Errorf("SMB listener unavailable")
	}
	defer connection.Close()
	_ = connection.SetDeadline(time.Now().Add(1200 * time.Millisecond))
	request := make([]byte, 4+64+36+6)
	length := len(request) - 4
	request[1] = byte(length >> 16)
	request[2] = byte(length >> 8)
	request[3] = byte(length)
	header := request[4:]
	copy(header, []byte{0xfe, 'S', 'M', 'B'})
	binary.LittleEndian.PutUint16(header[4:6], 64)
	binary.LittleEndian.PutUint16(header[14:16], 1)
	body := header[64:]
	binary.LittleEndian.PutUint16(body[0:2], 36)
	binary.LittleEndian.PutUint16(body[2:4], 3)
	binary.LittleEndian.PutUint16(body[4:6], 1)
	copy(body[12:28], []byte("router-release-1"))
	for index, dialect := range []uint16{0x0202, 0x0210, 0x0300} {
		binary.LittleEndian.PutUint16(body[36+index*2:], dialect)
	}
	if _, err = connection.Write(request); err != nil {
		return fmt.Errorf("SMB negotiation request failed")
	}
	netbios := make([]byte, 4)
	if _, err = io.ReadFull(connection, netbios); err != nil {
		return fmt.Errorf("SMB negotiation response unavailable")
	}
	size := int(netbios[1])<<16 | int(netbios[2])<<8 | int(netbios[3])
	if netbios[0] != 0 || size < 128 || size > 65536 {
		return fmt.Errorf("invalid SMB negotiation frame")
	}
	response := make([]byte, size)
	if _, err = io.ReadFull(connection, response); err != nil {
		return fmt.Errorf("SMB negotiation response incomplete")
	}
	if !bytes.Equal(response[:4], []byte{0xfe, 'S', 'M', 'B'}) || binary.LittleEndian.Uint32(response[8:12]) != 0 || binary.LittleEndian.Uint16(response[12:14]) != 0 || binary.LittleEndian.Uint16(response[64:66]) != 65 {
		return fmt.Errorf("SMB negotiation rejected")
	}
	dialect := binary.LittleEndian.Uint16(response[68:70])
	if dialect != 0x0202 && dialect != 0x0210 && dialect != 0x0300 {
		return fmt.Errorf("SMB selected an unexpected dialect")
	}
	return nil
}

func (r nativeRecoveryRuntime) originalManifest(name string, migration recoveryMigration) (recoveryManifest, error) {
	manifest, err := r.selectedManifest(name, migration.Baseline)
	if err != nil {
		return manifest, err
	}
	if migration.OriginalExecutable != filepath.Join(base, manifest.Binary) || migration.OriginalExecutableSHA256 != manifest.Files[manifest.Binary] {
		return manifest, fmt.Errorf("original executable does not match sealed baseline")
	}
	digest, err := sha256File(migration.OriginalExecutable)
	if err != nil || digest != manifest.Files[manifest.Binary] {
		return manifest, fmt.Errorf("original executable checksum changed; launcher recovery refused")
	}
	return manifest, nil
}

func (r nativeRecoveryRuntime) RestoreMigration(name string, migration recoveryMigration) error {
	entry, source, err := migrationBackup(r.root, name, migration)
	if err != nil {
		return err
	}
	if _, err = r.originalManifest(name, migration); err != nil {
		return err
	}
	target := filepath.Join(r.services, name, "run")
	info, err := os.Stat(r.home)
	if err != nil {
		return err
	}
	owner := info.Sys().(*syscall.Stat_t)
	expectedUID, expectedGID := int(owner.Uid), int(owner.Gid)
	anchor := r.home
	if name == "samba" {
		target = "/data/adb/router-samba/samba-root.sh"
		anchor = "/data/adb/router-samba"
		expectedUID = 0
		expectedGID = 0
	}
	if entry.UID != expectedUID || entry.GID != expectedGID {
		return fmt.Errorf("original launcher ownership is invalid")
	}
	for path := target; path != filepath.Dir(anchor); path = filepath.Dir(path) {
		stat, err := os.Lstat(path)
		if os.IsNotExist(err) && path == target {
			continue
		}
		if err != nil {
			return err
		}
		if stat.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("symbolic launcher recovery path")
		}
		if path == target && !stat.Mode().IsRegular() {
			return fmt.Errorf("nonregular launcher recovery path")
		}
	}
	data, err := os.ReadFile(source)
	if err != nil {
		return err
	}
	// A second recovery pass need not rewrite a launcher already restored.
	if current, err := sha256File(target); err == nil && current == entry.SHA256 {
		if stat, err := os.Stat(target); err == nil {
			owner := stat.Sys().(*syscall.Stat_t)
			if int(owner.Uid) == entry.UID && int(owner.Gid) == entry.GID && stat.Mode().Perm() == os.FileMode(entry.Mode) {
				return exec.Command("/system/bin/restorecon", target).Run()
			}
		}
	}
	temporary := target + ".recovery-new"
	_ = os.Remove(temporary)
	file, err := os.OpenFile(temporary, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	if _, err = file.Write(data); err == nil {
		err = file.Chown(entry.UID, entry.GID)
	}
	if err == nil {
		err = file.Chmod(os.FileMode(entry.Mode))
	}
	if err == nil {
		err = file.Sync()
	}
	file.Close()
	if err != nil {
		return err
	}
	if err = exec.Command("/system/bin/restorecon", temporary).Run(); err != nil {
		return fmt.Errorf("launcher label restoration failed")
	}
	if err = os.Rename(temporary, target); err != nil {
		return err
	}
	if err = exec.Command("/system/bin/restorecon", target).Run(); err != nil {
		return fmt.Errorf("launcher label restoration failed")
	}
	dir, err := os.Open(filepath.Dir(target))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func (r nativeRecoveryRuntime) MatchesOriginal(name string, migration recoveryMigration) error {
	if _, err := r.originalManifest(name, migration); err != nil {
		return err
	}
	pid, err := r.pid(name)
	if err != nil {
		return err
	}
	actual, err := os.Stat(filepath.Join(r.procRoot(), strconv.FormatUint(uint64(pid), 10), "exe"))
	if err != nil {
		return fmt.Errorf("original running executable unavailable")
	}
	expected, err := os.Stat(migration.OriginalExecutable)
	if err != nil || !os.SameFile(actual, expected) {
		return fmt.Errorf("original executable is not the supervised process")
	}
	return nil
}

func (r nativeRecoveryRuntime) ReadyOriginal(name string, migration recoveryMigration) error {
	manifest, err := r.originalManifest(name, migration)
	if err != nil {
		return err
	}
	if err = r.MatchesOriginal(name, migration); err != nil {
		return err
	}
	pid, err := r.pid(name)
	if err != nil {
		return err
	}
	process := filepath.Join(r.procRoot(), strconv.FormatUint(uint64(pid), 10))
	raw, err := os.ReadFile(filepath.Join(process, "maps"))
	if err != nil {
		return fmt.Errorf("original runtime mappings unavailable")
	}
	expected := map[string]bool{}
	for relative, digest := range manifest.Files {
		if strings.HasSuffix(relative, ".so") || strings.Contains(relative, ".so.") {
			expected[digest] = true
		}
	}
	for _, line := range strings.Split(string(raw), "\n") {
		fields := strings.Fields(line)
		if len(fields) < 6 || !strings.HasPrefix(fields[5], base+"/lib/") {
			continue
		}
		path := filepath.Join(process, "map_files", fields[0])
		digest, err := sha256File(path)
		if err != nil {
			digest, err = sha256File(filepath.Join(process, "root", strings.TrimPrefix(fields[5], "/")))
		}
		if err != nil || !expected[digest] {
			return fmt.Errorf("original runtime differs from the sealed baseline")
		}
	}
	return r.endpointReady(name)
}
