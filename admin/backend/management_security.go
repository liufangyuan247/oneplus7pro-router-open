package main

import (
	"crypto/tls"
	"fmt"
	"html/template"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"
)

type loginAttempt struct {
	Failures int
	Until    time.Time
}

func loginClientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

func (s *Server) allowLoginAttempt(r *http.Request) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	for key, attempt := range s.loginAttempts {
		if !time.Now().Before(attempt.Until) {
			delete(s.loginAttempts, key)
		}
	}
	attempt, exists := s.loginAttempts[loginClientIP(r)]
	if !exists && len(s.loginAttempts) >= 1024 {
		return false
	}
	return attempt.Failures < 5 || !time.Now().Before(attempt.Until)
}

func (s *Server) recordLoginFailure(r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	for key, attempt := range s.loginAttempts {
		if !now.Before(attempt.Until) {
			delete(s.loginAttempts, key)
		}
	}
	if s.loginAttempts == nil {
		s.loginAttempts = make(map[string]loginAttempt)
	}
	// Bound memory even when many addresses probe the login endpoint.
	if _, exists := s.loginAttempts[loginClientIP(r)]; !exists && len(s.loginAttempts) >= 1024 {
		return
	}
	key := loginClientIP(r)
	attempt := s.loginAttempts[key]
	if attempt.Failures == 0 {
		attempt.Until = now.Add(10 * time.Minute)
	}
	attempt.Failures++
	s.loginAttempts[key] = attempt
}

func browserRequestAllowed(r *http.Request) bool {
	return !strings.EqualFold(r.Header.Get("Sec-Fetch-Site"), "cross-site") && sameOrigin(r)
}

func requestHostname(r *http.Request) string {
	u, err := url.Parse("http://" + r.Host)
	if err != nil || u.User != nil || u.Path != "" {
		return ""
	}
	return strings.ToLower(u.Hostname())
}

func trustedLocalRequest(r *http.Request) bool {
	if !isLoopbackRequest(r) || !browserRequestAllowed(r) {
		return false
	}
	for _, name := range []string{"Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP"} {
		if len(r.Header.Values(name)) != 0 {
			return false
		}
	}
	host := requestHostname(r)
	ip := net.ParseIP(host)
	return host == "localhost" || (ip != nil && ip.IsLoopback())
}

func managementHTTPSRedirect(next http.Handler, port string, hosts []string, public func(*http.Request) bool) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil && !trustedLocalRequest(r) && !public(r) {
			host := requestHostname(r)
			found := false
			for _, allowed := range hosts {
				found = found || strings.EqualFold(host, allowed)
			}
			if !found {
				http.Error(w, "unknown management host", http.StatusBadRequest)
				return
			}
			// Do not accept passwords, cookies or mutations over remote HTTP.
			if r.Method != http.MethodGet && r.Method != http.MethodHead {
				jsonOut(w, http.StatusUpgradeRequired, map[string]string{"error": "HTTPS required"})
				return
			}
			target := &url.URL{Scheme: "https", Host: net.JoinHostPort(host, port), Path: r.URL.Path, RawPath: r.URL.RawPath, RawQuery: r.URL.RawQuery}
			http.Redirect(w, r, target.String(), http.StatusTemporaryRedirect)
			return
		}
		next.ServeHTTP(w, r)
	})
}

// Only routes whose upstream handlers already require a Runner credential may
// bypass browser login. An arbitrary Authorization header is never sufficient.
var studioRunnerPath = regexp.MustCompile(`^/api/runners/[0-9a-fA-F-]{36}/(heartbeat|authorized-roots|agent-data|agent-proposals|requirement-chats/[0-9a-fA-F-]{36}/read-data|operations/(claim|[0-9a-fA-F-]{36}/(renew|scan-result|failure|git-release-result|historical-git-release-result|git-inspection-result|scaffold-result|sync-requirements-result|requirement-chat-progress|requirement-chat-result|analysis-result|file-plan|file-content|file-result)))$`)

func studioRunnerRequest(r *http.Request) bool {
	if r.URL.RawPath != "" || strings.Contains(r.URL.Path, "//") || !strings.HasPrefix(r.Header.Get("Authorization"), "Bearer ") {
		return false
	}
	if !studioRunnerPath.MatchString(r.URL.Path) {
		return false
	}
	if r.Method == http.MethodGet {
		return strings.HasSuffix(r.URL.Path, "/agent-data") || strings.HasSuffix(r.URL.Path, "/read-data") || strings.HasSuffix(r.URL.Path, "/file-plan") || strings.HasSuffix(r.URL.Path, "/file-content")
	}
	if r.Method == http.MethodPut {
		return strings.HasSuffix(r.URL.Path, "/authorized-roots")
	}
	if r.Method == http.MethodPatch {
		return strings.HasSuffix(r.URL.Path, "/renew")
	}
	return r.Method == http.MethodPost && !strings.HasSuffix(r.URL.Path, "/authorized-roots") && !strings.HasSuffix(r.URL.Path, "/agent-data") && !strings.HasSuffix(r.URL.Path, "/read-data") && !strings.HasSuffix(r.URL.Path, "/file-plan") && !strings.HasSuffix(r.URL.Path, "/file-content") && !strings.HasSuffix(r.URL.Path, "/renew")
}

func (s *Server) studioGateway(target *url.URL) http.Handler {
	proxy := &httputil.ReverseProxy{
		Rewrite: func(p *httputil.ProxyRequest) {
			p.SetURL(target)
			p.Out.Host = p.In.Host
			p.SetXForwarded()
			// StudioOS does not need the router's session credential.
			cookies := p.Out.Cookies()
			p.Out.Header.Del("Cookie")
			for _, cookie := range cookies {
				if cookie.Name != "router_session" {
					p.Out.AddCookie(cookie)
				}
			}
		},
		FlushInterval: -1, // Preserve streamed assistant responses.
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, err error) {
			log.Printf("StudioOS gateway upstream: %v", err)
			jsonOut(w, 502, map[string]string{"error": "StudioOS temporarily unavailable"})
		},
	}
	protected := s.auth(proxy.ServeHTTP)
	return securityHeaders(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/_router/login" {
			if r.Method == http.MethodPost {
				s.login(w, r)
				return
			}
			if !method(w, r, http.MethodGet) {
				return
			}
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_ = studioLoginPage.Execute(w, nil)
			return
		}
		if !browserRequestAllowed(r) {
			http.Error(w, "origin rejected", 403)
			return
		}
		if studioRunnerRequest(r) || (r.Method == http.MethodGet && (r.URL.Path == "/api/health" || r.URL.Path == "/finance/api/health")) {
			proxy.ServeHTTP(w, r)
			return
		}
		if !trustedLocalRequest(r) && r.Method == http.MethodGet && strings.Contains(r.Header.Get("Accept"), "text/html") {
			// Check before sending any application HTML, not just its APIs.
			check := authStatusWriter{header: make(http.Header)}
			s.auth(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })(&check, r)
			if check.status != 204 {
				http.Redirect(w, r, "/_router/login", http.StatusSeeOther)
				return
			}
		}
		protected(w, r)
	}))
}

type authStatusWriter struct {
	header http.Header
	status int
}

func (w *authStatusWriter) Header() http.Header         { return w.header }
func (w *authStatusWriter) WriteHeader(status int)      { w.status = status }
func (w *authStatusWriter) Write(p []byte) (int, error) { return len(p), nil }

var studioLoginPage = template.Must(template.New("login").Parse(`<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>StudioOS · 安全登录</title><style>body{margin:0;background:#f4f7fc;color:#25334c;font:16px system-ui;display:grid;place-items:center;min-height:100vh}main{background:white;border-radius:24px;padding:36px;max-width:360px;width:calc(100% - 96px);box-shadow:0 15px 60px #20345915}h1{font-size:28px}p,small{color:#63728b;line-height:1.7}input,button{box-sizing:border-box;width:100%;padding:14px;border:1px solid #dce3ed;border-radius:10px;font:inherit;margin:12px 0}button{background:#3768e8;color:white;border:0;cursor:pointer}#error{color:#b52a41}</style><main><h1>登录 StudioOS</h1><p>项目与财税数据已受保护。请输入路由后台的管理员密码。</p><form id="login"><label>管理员密码<input id="password" type="password" autocomplete="current-password" required autofocus></label><button id="submit">登录</button><p id="error" role="alert"></p></form><small>登录最长有效 8 小时。路由手机可通过本机地址恢复访问。</small></main><script>document.getElementById('login').onsubmit=async function(e){e.preventDefault();var b=document.getElementById('submit');b.disabled=true;try{var r=await fetch('/_router/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('password').value})});if(!r.ok){var v=await r.json();throw Error(v.error||'登录失败')}location.replace('/')}catch(e){document.getElementById('error').textContent=e.message}finally{b.disabled=false}};</script></html>`))

func (s *Server) serveManagement(admin http.Handler) error {
	tlsAddress := os.Getenv("ROUTER_ADMIN_HTTPS_LISTEN")
	type endpoint struct {
		address string
		handler http.Handler
		tls     bool
		stream  bool
	}
	endpoints := []endpoint{}
	var tlsConfig *tls.Config
	hosts := strings.FieldsFunc(env("ROUTER_HTTPS_HOSTS", "127.0.0.1,localhost,::1"), func(r rune) bool { return r == ',' })
	if tlsAddress != "" {
		var err error
		tlsConfig, err = s.managementTLSConfig(hosts)
		if err != nil {
			return err
		}
		_, port, err := net.SplitHostPort(tlsAddress)
		if err != nil {
			return err
		}
		adminHTTP := managementHTTPSRedirect(admin, port, hosts, func(r *http.Request) bool {
			return strings.HasPrefix(r.URL.Path, subscriptionRelayPrefix) || r.URL.Path == "/api/health" || r.URL.Path == "/router-ca.crt"
		})
		endpoints = append(endpoints, endpoint{env("ROUTER_ADMIN_LISTEN", defaultListen), adminHTTP, false, false}, endpoint{tlsAddress, admin, true, false})
	} else {
		endpoints = append(endpoints, endpoint{env("ROUTER_ADMIN_LISTEN", defaultListen), admin, false, false})
	}
	if address := os.Getenv("ROUTER_STUDIO_LISTEN"); address != "" {
		if tlsConfig == nil {
			return fmt.Errorf("StudioOS gateway requires HTTPS")
		}
		target, err := url.Parse(env("ROUTER_STUDIO_UPSTREAM", "http://127.0.0.1:18000"))
		if err != nil || target.Scheme != "http" || target.Host != "127.0.0.1:18000" {
			return fmt.Errorf("StudioOS upstream must be loopback port 18000")
		}
		gateway := s.studioGateway(target)
		tlsListen := env("ROUTER_STUDIO_HTTPS_LISTEN", "0.0.0.0:8443")
		_, port, err := net.SplitHostPort(tlsListen)
		if err != nil {
			return err
		}
		gatewayHTTP := managementHTTPSRedirect(gateway, port, hosts, func(r *http.Request) bool {
			return studioRunnerRequest(r) || (r.Method == http.MethodGet && (r.URL.Path == "/api/health" || r.URL.Path == "/finance/api/health"))
		})
		endpoints = append(endpoints, endpoint{address, gatewayHTTP, false, true}, endpoint{tlsListen, gateway, true, true})
	}
	listeners := []net.Listener{}
	defer func() {
		for _, listener := range listeners {
			_ = listener.Close()
		}
	}()
	for _, ep := range endpoints {
		listener, err := net.Listen("tcp", ep.address)
		if err != nil {
			return err
		}
		listeners = append(listeners, listener)
	}
	errors := make(chan error, len(endpoints))
	for i, ep := range endpoints {
		server := &http.Server{Handler: ep.handler, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 1 << 20}
		if !ep.stream {
			server.ReadTimeout = 15 * time.Second
			server.WriteTimeout = 120 * time.Second
		}
		listener := listeners[i]
		scheme := "http"
		if ep.tls {
			listener = tls.NewListener(listener, tlsConfig)
			scheme = "https"
		}
		log.Printf("Management listener %s://%s", scheme, ep.address)
		go func() { errors <- server.Serve(listener) }()
	}
	return <-errors
}
