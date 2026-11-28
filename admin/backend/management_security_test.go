package main

import (
	"crypto/tls"
	"crypto/x509"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestLocalRecoveryCannotBeForwardedOrRebound(t *testing.T) {
	for _, tt := range []struct {
		name, peer, host, header, value string
		want                            int
	}{
		{"local phone", "127.0.0.1:2345", "127.0.0.1:9090", "", "", 204},
		{"local IPv6", "[::1]:2345", "[::1]:9090", "", "", 204},
		{"LAN", "192.168.2.50:2345", "192.168.2.1:9090", "", "", 401},
		{"forged Host", "192.168.2.50:2345", "127.0.0.1:9090", "", "", 401},
		{"forged forwarding", "192.168.2.50:2345", "127.0.0.1:9090", "X-Forwarded-For", "127.0.0.1", 401},
		{"reverse proxy", "127.0.0.1:2345", "127.0.0.1:9090", "X-Forwarded-For", "192.168.2.50", 401},
		{"DNS rebinding", "127.0.0.1:2345", "evil.example:9090", "", "", 401},
		{"foreign Origin on GET", "127.0.0.1:2345", "127.0.0.1:9090", "Origin", "https://evil.example", 403},
		{"cross-site GET", "127.0.0.1:2345", "127.0.0.1:9090", "Sec-Fetch-Site", "cross-site", 403},
	} {
		t.Run(tt.name, func(t *testing.T) {
			s := &Server{sessions: map[string]authSession{}}
			r := httptest.NewRequest("GET", "http://"+tt.host+"/api/snapshot", nil)
			r.RemoteAddr = tt.peer
			if tt.header != "" {
				r.Header.Set(tt.header, tt.value)
			}
			w := httptest.NewRecorder()
			s.auth(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })(w, r)
			if w.Code != tt.want {
				t.Fatalf("status %d: %s", w.Code, w.Body.String())
			}
		})
	}
}

func TestLoginIsSecureFiniteAndNeverRemembered(t *testing.T) {
	s := &Server{data: t.TempDir(), password: "test-password", sessions: map[string]authSession{}}
	r := httptest.NewRequest("POST", "https://router.test/api/login", strings.NewReader(`{"password":"test-password","remember":true}`))
	w := httptest.NewRecorder()
	s.login(w, r)
	if w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	c := w.Result().Cookies()[0]
	if !c.Secure || !c.HttpOnly || c.SameSite != http.SameSiteStrictMode || c.MaxAge != 0 || !c.Expires.IsZero() {
		t.Fatalf("unsafe cookie: %+v", c)
	}
	if _, err := os.Stat(s.rememberedSessionsPath()); !os.IsNotExist(err) {
		t.Fatal("session persisted", err)
	}
	expires := s.sessions[sessionKey(c.Value)].Expires
	if time.Until(expires) > 8*time.Hour || time.Until(expires) < 7*time.Hour {
		t.Fatal(expires)
	}
	protected := s.auth(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })
	r = httptest.NewRequest("GET", "https://router.test/api/snapshot", nil)
	r.AddCookie(c)
	w = httptest.NewRecorder()
	protected(w, r)
	if w.Code != 204 || !s.sessions[sessionKey(c.Value)].Expires.Equal(expires) {
		t.Fatal("session extended", w.Code)
	}
	s.sessions[sessionKey(c.Value)] = authSession{Expires: time.Now().Add(-time.Second)}
	w = httptest.NewRecorder()
	protected(w, r)
	if w.Code != 401 {
		t.Fatal("expired login accepted")
	}
	restarted := &Server{sessions: map[string]authSession{}}
	w = httptest.NewRecorder()
	restarted.auth(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })(w, r)
	if w.Code != 401 {
		t.Fatal("session survived restart")
	}
}

func TestOldPersistentSessionsDiscarded(t *testing.T) {
	s := &Server{data: t.TempDir(), sessions: map[string]authSession{}}
	if err := os.MkdirAll(filepath.Dir(s.rememberedSessionsPath()), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(s.rememberedSessionsPath(), []byte(`{"old":{"persistent":true}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if err := s.discardLegacySessions(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(s.rememberedSessionsPath()); !os.IsNotExist(err) {
		t.Fatal("legacy sessions remain")
	}
}

func TestLoginRejectsCrossSiteAndLimitsFailures(t *testing.T) {
	s := &Server{password: "right", sessions: map[string]authSession{}}
	r := httptest.NewRequest("POST", "https://router.test/api/login", strings.NewReader(`{"password":"right"}`))
	r.Header.Set("Origin", "https://evil.test")
	w := httptest.NewRecorder()
	s.login(w, r)
	if w.Code != 403 {
		t.Fatal(w.Code)
	}
	for i := 0; i < 5; i++ {
		s.recordLoginFailure(r)
	}
	r = httptest.NewRequest("POST", "https://router.test/api/login", strings.NewReader(`{"password":"right"}`))
	w = httptest.NewRecorder()
	s.login(w, r)
	if w.Code != 429 {
		t.Fatal(w.Code)
	}
}

func TestManagementTransportPreservesRelayAndRequiresTLS(t *testing.T) {
	h := managementHTTPSRedirect(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) }), "9443", []string{"192.168.2.1"}, func(r *http.Request) bool { return strings.HasPrefix(r.URL.Path, "/sub/") })
	for _, tt := range []struct {
		method, path string
		want         int
	}{{"GET", "/", 307}, {"GET", "/sub/id/token/nodes.yaml", 204}, {"POST", "/api/login", 426}} {
		r := httptest.NewRequest(tt.method, "http://192.168.2.1:9090"+tt.path, nil)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tt.want {
			t.Fatal(tt, w.Code)
		}
		if w.Code == 307 && w.Header().Get("Location") != "https://192.168.2.1:9443/" {
			t.Fatal(w.Header())
		}
	}
}

func TestHTTPSManagementKeepsExistingRelayDownloadTransport(t *testing.T) {
	t.Setenv("ROUTER_ADMIN_HTTPS_LISTEN", "0.0.0.0:9443")
	t.Setenv("ROUTER_ADMIN_LISTEN", "0.0.0.0:9090")
	for _, host := range []string{"192.0.2.1", "router.example", "[fd00::1]"} {
		r := httptest.NewRequest("GET", "https://"+host+":9443/api/mihomo/subscriptions/relay", nil)
		got := relayDownloadURL(r, "/sub/id/capability/nodes.yaml")
		want := "http://" + host + ":9090/sub/id/capability/nodes.yaml"
		if got != want {
			t.Fatalf("got %s, want %s", got, want)
		}
	}
}

func TestStudioGatewayBlocksDataAndKeepsRunnerAuthentication(t *testing.T) {
	calls := 0
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Host != "router.test" && r.Host != "127.0.0.1:8000" {
			t.Error("external Host lost", r.Host)
		}
		if r.Header.Get("X-Forwarded-Host") != r.Host {
			t.Error("forwarded Host lost")
		}
		if _, err := r.Cookie("router_session"); err == nil {
			t.Error("router credential reached upstream")
		}
		if strings.HasPrefix(r.URL.Path, "/api/runners/") {
			w.WriteHeader(401)
			return
		}
		w.WriteHeader(204)
	}))
	defer upstream.Close()
	u, _ := url.Parse(upstream.URL)
	s := &Server{sessions: map[string]authSession{"": {}}}
	h := s.studioGateway(u)
	for _, tt := range []struct {
		method, path, accept, token string
		want                        int
	}{
		{"GET", "/api/projects", "", "", 401},
		{"GET", "/finance/api/companies", "", "", 401},
		{"GET", "/", "text/html", "", 303},
		{"GET", "/api/projects", "", "arbitrary", 401},
		{"GET", "/_router/login", "text/html", "", 200},
		{"POST", "/api/runners/11111111-1111-1111-1111-111111111111/heartbeat", "", "invalid", 401},
	} {
		r := httptest.NewRequest(tt.method, "https://router.test"+tt.path, nil)
		r.Header.Set("Accept", tt.accept)
		if tt.token != "" {
			r.Header.Set("Authorization", "Bearer "+tt.token)
		}
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tt.want {
			t.Fatal(tt, w.Code, w.Body.String())
		}
	}
	if calls != 1 {
		t.Fatal("unauthenticated application requests reached upstream", calls)
	}
	s.sessions[sessionKey("valid")] = authSession{Expires: time.Now().Add(time.Hour)}
	r := httptest.NewRequest("GET", "https://router.test/api/projects", nil)
	r.AddCookie(&http.Cookie{Name: "router_session", Value: "valid"})
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 204 {
		t.Fatal(w.Code)
	}
	r = httptest.NewRequest("GET", "http://127.0.0.1:8000/api/projects", nil)
	r.RemoteAddr = "127.0.0.1:12345"
	w = httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 204 {
		t.Fatal("local StudioOS recovery failed", w.Code)
	}
}

func TestManagementTLSValidatesAndKeepsCAAcrossRestart(t *testing.T) {
	s := &Server{data: t.TempDir()}
	config, err := s.managementTLSConfig([]string{"router.test", "127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	caPath := filepath.Join(s.data, "admin/tls/router-ca.crt")
	ca, err := os.ReadFile(caPath)
	if err != nil {
		t.Fatal(err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(ca) {
		t.Fatal("invalid CA")
	}
	web := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, "ok") }))
	web.TLS = config
	initial, err := config.GetCertificate(&tls.ClientHelloInfo{})
	if err != nil {
		t.Fatal(err)
	}
	web.TLS.Certificates = []tls.Certificate{*initial}
	web.StartTLS()
	defer web.Close()
	client := &http.Client{Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: pool}}}
	res, err := client.Get(web.URL)
	if err != nil {
		t.Fatal(err)
	}
	res.Body.Close()
	config2, err := s.managementTLSConfig([]string{"router.test", "127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	cert, err := config2.GetCertificate(&tls.ClientHelloInfo{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := cert.Leaf.Verify(x509.VerifyOptions{DNSName: "router.test", Roots: pool}); err != nil {
		t.Fatal(err)
	}
	if err := cert.Leaf.VerifyHostname("evil.test"); err == nil {
		t.Fatal("certificate covers wrong host")
	}
	info, err := os.Stat(filepath.Join(s.data, "admin/tls/router-ca.key"))
	if err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm() != 0600 {
		t.Fatal("CA key permissions", info.Mode())
	}
}
