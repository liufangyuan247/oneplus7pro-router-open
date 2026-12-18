//go:build android

package main

import (
	"bytes"
	"crypto/rand"
	"encoding/binary"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

func localRecoveryIP(value string) (net.IP, error) {
	ip := net.ParseIP(value)
	if ip == nil {
		return nil, fmt.Errorf("readiness bind address is not an IP literal")
	}
	if ip.IsUnspecified() {
		if ip.To4() != nil {
			return net.IPv4(127, 0, 0, 1), nil
		}
		return net.IPv6loopback, nil
	}
	if ip.IsLoopback() {
		return ip, nil
	}
	addresses, err := net.InterfaceAddrs()
	if err != nil {
		return nil, fmt.Errorf("local readiness addresses unavailable")
	}
	for _, address := range addresses {
		host, _, err := net.ParseCIDR(address.String())
		if err == nil && host.Equal(ip) {
			return ip, nil
		}
	}
	return nil, fmt.Errorf("readiness bind address is not assigned to this device")
}

func (r nativeRecoveryRuntime) searxngHealthEndpoint() (string, error) {
	host, port := "127.0.0.1", 8888
	raw, err := os.ReadFile(filepath.Join(r.home, "router-data/searxng/listen.env"))
	if err != nil && !os.IsNotExist(err) {
		return "", fmt.Errorf("SearXNG listen settings unavailable")
	}
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(line), "export "))
		parts := strings.SplitN(line, "=", 2)
		if len(parts) != 2 {
			continue
		}
		key, value := strings.TrimSpace(parts[0]), strings.TrimSpace(parts[1])
		if len(value) >= 2 && ((value[0] == '\'' && value[len(value)-1] == '\'') || (value[0] == '"' && value[len(value)-1] == '"')) {
			value = value[1 : len(value)-1]
		}
		switch key {
		case "SEARXNG_BIND_ADDRESS":
			host = value
		case "SEARXNG_PORT":
			value, err := strconv.Atoi(value)
			if err != nil || value < 1 || value > 65535 {
				return "", fmt.Errorf("SearXNG readiness port invalid")
			}
			port = value
		}
	}
	ip, err := localRecoveryIP(host)
	if err != nil {
		return "", err
	}
	return "http://" + net.JoinHostPort(ip.String(), strconv.Itoa(port)) + "/healthz", nil
}

func adguardDNSBinding(raw []byte) (string, int, error) {
	inside, hosts := false, false
	port := 0
	var values []string
	for _, line := range strings.Split(string(raw), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		if !inside {
			if line == "dns:" {
				inside = true
			}
			continue
		}
		if line[0] != ' ' && line[0] != '\t' {
			break
		}
		if strings.HasPrefix(trimmed, "port:") {
			value := strings.TrimSpace(strings.TrimPrefix(trimmed, "port:"))
			number, err := strconv.Atoi(value)
			if err != nil || number < 1 || number > 65535 {
				return "", 0, fmt.Errorf("AdGuard DNS port invalid")
			}
			port = number
			hosts = false
			continue
		}
		if trimmed == "bind_hosts:" {
			hosts = true
			continue
		}
		if hosts {
			if strings.HasPrefix(trimmed, "- ") {
				values = append(values, strings.Trim(strings.TrimSpace(strings.TrimPrefix(trimmed, "- ")), "\"'"))
			} else {
				hosts = false
			}
		}
	}
	if !inside || port == 0 || len(values) == 0 {
		return "", 0, fmt.Errorf("AdGuard DNS bind settings missing")
	}
	for _, value := range values {
		if ip, err := localRecoveryIP(value); err == nil {
			return ip.String(), port, nil
		}
	}
	return "", 0, fmt.Errorf("AdGuard DNS has no local readiness address")
}

func skipDNSName(packet []byte, offset int) (int, error) {
	for labels := 0; labels < 128; labels++ {
		if offset >= len(packet) {
			return 0, fmt.Errorf("DNS name truncated")
		}
		length := int(packet[offset])
		offset++
		if length == 0 {
			return offset, nil
		}
		if length&0xc0 == 0xc0 {
			if offset >= len(packet) || ((length&0x3f)<<8|int(packet[offset])) >= len(packet) {
				return 0, fmt.Errorf("DNS compression pointer invalid")
			}
			return offset + 1, nil
		}
		if length > 63 || offset+length > len(packet) {
			return 0, fmt.Errorf("DNS label invalid")
		}
		offset += length
	}
	return 0, fmt.Errorf("DNS name too long")
}

func validAdguardDNSResponse(query, response []byte) bool {
	if len(query) < 12 || len(response) < len(query) || !bytes.Equal(query[:2], response[:2]) || response[2]&0x80 == 0 || response[3]&15 != 0 || binary.BigEndian.Uint16(response[4:6]) != 1 {
		return false
	}
	if !bytes.Equal(query[12:], response[12:len(query)]) {
		return false
	}
	answers := int(binary.BigEndian.Uint16(response[6:8]))
	if answers < 1 || answers > 32 {
		return false
	}
	offset := len(query)
	for i := 0; i < answers; i++ {
		next, err := skipDNSName(response, offset)
		if err != nil || next+10 > len(response) {
			return false
		}
		kind, class, size := binary.BigEndian.Uint16(response[next:]), binary.BigEndian.Uint16(response[next+2:]), int(binary.BigEndian.Uint16(response[next+8:]))
		offset = next + 10
		if offset+size > len(response) {
			return false
		}
		if kind == 1 && class == 1 && size == 4 && bytes.Equal(response[offset:offset+4], []byte{127, 0, 0, 1}) {
			return true
		}
		offset += size
	}
	return false
}

func adguardDNSProbe(address string) error {
	question := []byte{14, 'a', 'd', 'g', 'u', 'a', 'r', 'd', '-', 'h', 'e', 'a', 'l', 't', 'h', 7, 'i', 'n', 'v', 'a', 'l', 'i', 'd', 0, 0, 1, 0, 1}
	query := make([]byte, 12+len(question))
	if _, err := rand.Read(query[:2]); err != nil {
		return err
	}
	query[2] = 1
	query[5] = 1
	copy(query[12:], question)
	connection, err := net.DialTimeout("udp", address, 1200*time.Millisecond)
	if err != nil {
		return fmt.Errorf("AdGuard DNS listener unavailable")
	}
	defer connection.Close()
	_ = connection.SetDeadline(time.Now().Add(1200 * time.Millisecond))
	if _, err = connection.Write(query); err != nil {
		return fmt.Errorf("AdGuard DNS query failed")
	}
	response := make([]byte, 4096)
	count, err := connection.Read(response)
	if err != nil || !validAdguardDNSResponse(query, response[:count]) {
		return fmt.Errorf("AdGuard DNS health rewrite did not answer correctly")
	}
	return nil
}

func (r nativeRecoveryRuntime) adguardDNSReady() error {
	raw, err := os.ReadFile(filepath.Join(r.home, "router-data/adguardhome/AdGuardHome.yaml"))
	if err != nil {
		return fmt.Errorf("AdGuard DNS settings unavailable")
	}
	host, port, err := adguardDNSBinding(raw)
	if err != nil {
		return err
	}
	return adguardDNSProbe(net.JoinHostPort(host, strconv.Itoa(port)))
}
