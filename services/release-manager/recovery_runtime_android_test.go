//go:build android

package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func TestNativeReadinessChecksProcessInodeAndPrivateMappedLibraries(t *testing.T) {
	root, services, old, _ := recoveryFixture(t, "cpa", "prepared")
	proc := t.TempDir()
	process := filepath.Join(proc, "1234")
	os.MkdirAll(filepath.Join(process, "map_files"), 0700)
	slot := filepath.Join(root, "cpa/releases", old)
	if err := os.Link(filepath.Join(slot, "bin/app"), filepath.Join(process, "exe")); err != nil {
		t.Fatal(err)
	}
	status := make([]byte, 20)
	binary.LittleEndian.PutUint32(status[12:16], 1234)
	status[19] = 1
	os.MkdirAll(filepath.Join(services, "cpa/supervise"), 0700)
	os.WriteFile(filepath.Join(services, "cpa/supervise/status"), status, 0600)
	runtime := nativeRecoveryRuntime{root: root, services: services, home: t.TempDir(), proc: proc}
	if err := runtime.Matches("cpa", old); err != nil {
		t.Fatal(err)
	}
	if err := runtime.Matches("cpa", strings.Repeat("b", 32)); err == nil {
		t.Fatal("wrong process inode accepted")
	}
	if err := runtime.Matches("kms", old); err == nil {
		t.Fatal("protected service accepted")
	}
	lib := filepath.Join(slot, "lib/libfixture.so")
	os.MkdirAll(filepath.Dir(lib), 0755)
	os.WriteFile(lib, []byte("private runtime"), 0644)
	manifestRaw, _ := os.ReadFile(filepath.Join(slot, "manifest.json"))
	var manifest recoveryManifest
	jsonUnmarshalForFixture(t, manifestRaw, &manifest)
	manifest.Files["lib/libfixture.so"], _ = sha256File(lib)
	atomicRecoveryJSON(filepath.Join(slot, "manifest.json"), manifest)
	os.Link(lib, filepath.Join(process, "map_files/1000-2000"))
	os.WriteFile(filepath.Join(process, "maps"), []byte("1000-2000 r-xp 0 00:00 1 "+base+"/lib/libfixture.so\n"), 0600)
	if err := runtime.privateMappings("cpa", old); err != nil {
		t.Fatal("namespace-mounted private library rejected:", err)
	}
	os.Remove(filepath.Join(process, "map_files/1000-2000"))
	os.WriteFile(filepath.Join(process, "map_files/1000-2000"), []byte("shared base differs"), 0600)
	if err := runtime.privateMappings("cpa", old); err == nil {
		t.Fatal("shared base mapping accepted")
	}
}

func jsonUnmarshalForFixture(t *testing.T, raw []byte, target any) {
	t.Helper()
	if err := json.Unmarshal(raw, target); err != nil {
		t.Fatal(err)
	}
}

func TestReadinessHTTPAllowsExpectedAuthenticationAndRejectsFailure(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/auth" {
			w.WriteHeader(401)
			return
		}
		if r.URL.Path == "/fail" {
			w.WriteHeader(503)
			return
		}
		if r.Header.Get("Content-Type") != "application/json" {
			t.Error("JSON header missing")
		}
		w.Write([]byte(`{"ready":true}`))
	}))
	defer server.Close()
	if _, _, err := recoveryHTTP(recoveryHTTPClient(), "GET", server.URL+"/auth", nil, 200, 401); err != nil {
		t.Fatal(err)
	}
	if _, _, err := recoveryHTTP(recoveryHTTPClient(), "GET", server.URL+"/fail", nil, 200, 401); err == nil {
		t.Fatal("HTTP503 marked ready")
	}
	if body, _, err := recoveryHTTP(recoveryHTTPClient(), "POST", server.URL, []byte("{}"), 200); err != nil || !bytes.Contains(body, []byte("true")) {
		t.Fatal("valid response rejected", err)
	}
}

func TestSMBReadinessRequiresSuccessfulProtocolNegotiation(t *testing.T) {
	for _, valid := range []bool{true, false} {
		listener, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan bool, 1)
		go func() {
			connection, err := listener.Accept()
			if err != nil {
				done <- false
				return
			}
			defer connection.Close()
			netbios := make([]byte, 4)
			if _, err = io.ReadFull(connection, netbios); err != nil {
				done <- false
				return
			}
			size := int(netbios[1])<<16 | int(netbios[2])<<8 | int(netbios[3])
			request := make([]byte, size)
			if _, err = io.ReadFull(connection, request); err != nil {
				done <- false
				return
			}
			if len(request) < 100 || !bytes.Equal(request[:4], []byte{0xfe, 'S', 'M', 'B'}) || binary.LittleEndian.Uint16(request[64:66]) != 36 {
				done <- false
				return
			}
			response := make([]byte, 4+128)
			response[3] = 128
			header := response[4:]
			copy(header, []byte{0xfe, 'S', 'M', 'B'})
			binary.LittleEndian.PutUint16(header[4:6], 64)
			binary.LittleEndian.PutUint16(header[64:66], 65)
			binary.LittleEndian.PutUint16(header[68:70], 0x0300)
			if !valid {
				binary.LittleEndian.PutUint32(header[8:12], 0xc0000001)
			}
			_, err = connection.Write(response)
			done <- err == nil
		}()
		err = smbNegotiateReady(listener.Addr().String())
		if (err == nil) != valid {
			t.Fatalf("SMB readiness valid=%v, error=%v", valid, err)
		}
		listener.Close()
		if !<-done {
			t.Fatal("SMB fixture did not receive a valid negotiation")
		}
	}
}

func TestSearxngListenSettingsAreParsedWithoutShellAndRestrictedToLocalAddresses(t *testing.T) {
	home := t.TempDir()
	folder := filepath.Join(home, "router-data/searxng")
	os.MkdirAll(folder, 0700)
	path := filepath.Join(folder, "listen.env")
	runtime := nativeRecoveryRuntime{home: home}
	os.WriteFile(path, []byte("export SEARXNG_BIND_ADDRESS='127.0.0.1'\nexport SEARXNG_PORT=8899\n"), 0600)
	if endpoint, err := runtime.searxngHealthEndpoint(); err != nil || endpoint != "http://127.0.0.1:8899/healthz" {
		t.Fatal(endpoint, err)
	}
	for _, bad := range []string{"198.51.100.77", "$(touch /tmp/never-execute)", "example.org"} {
		os.WriteFile(path, []byte("export SEARXNG_BIND_ADDRESS='"+bad+"'\n"), 0600)
		if _, err := runtime.searxngHealthEndpoint(); err == nil {
			t.Fatal("unsafe bind accepted", bad)
		}
	}
}

func TestAdguardBindingAndDNSProtocolAreValidated(t *testing.T) {
	host, port, err := adguardDNSBinding([]byte("http:\n  address: 0.0.0.0:3001\ndns:\n  bind_hosts:\n    - 0.0.0.0\n  port: 5354\nusers:\n  - name: fixture\n"))
	if err != nil || host != "127.0.0.1" || port != 5354 {
		t.Fatal(host, port, err)
	}
	listener, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	done := make(chan bool, 1)
	go func() {
		query := make([]byte, 4096)
		count, address, err := listener.ReadFrom(query)
		if err != nil {
			done <- false
			return
		}
		query = query[:count]
		response := append([]byte(nil), query...)
		response[2] = 0x81
		response[3] = 0x80
		response[7] = 1
		response = append(response, 0xc0, 0x0c, 0, 1, 0, 1, 0, 0, 0, 0, 0, 4, 127, 0, 0, 1)
		valid := validAdguardDNSResponse(query, response)
		changed := append([]byte(nil), response...)
		changed[0] ^= 0xff
		if validAdguardDNSResponse(query, changed) {
			valid = false
		}
		changed = append([]byte(nil), response...)
		changed[len(changed)-1] = 2
		if validAdguardDNSResponse(query, changed) {
			valid = false
		}
		_, err = listener.WriteTo(response, address)
		done <- valid && err == nil
	}()
	if err := adguardDNSProbe(net.JoinHostPort(host, strconv.Itoa(listener.LocalAddr().(*net.UDPAddr).Port))); err != nil {
		t.Fatal(err)
	}
	if !<-done {
		t.Fatal("DNS response identity validation failed")
	}
}

// Explicit read-only integration mode. It sends only version/health/DNS rewrite/
// SMB negotiation/MCP initialize requests; it never invokes tools or controls a
// supervisor. Ordinary fixture runs do not contact any existing application.
func TestLiveProtocolsOnlyWhenExplicitlyRequested(t *testing.T) {
	if os.Getenv("ROUTER_LIVE_PROTOCOL_CHECKS") != "1" {
		t.Skip("live interface checks not requested")
	}
	runtime := nativeRecoveryRuntime{home: "/data/data/com.termux/files/home"}
	for _, name := range recoverServices {
		t.Run(name, func(t *testing.T) {
			if err := runtime.endpointReady(name); err != nil {
				t.Errorf("%s: %v", name, err)
			}
		})
	}
}
