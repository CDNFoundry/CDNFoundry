package main

import (
	"crypto/tls"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
)

// keyExchangeOrigin is a TLS origin that refuses a first message whose groups `accepts` rejects, and returns the groups of every one it was sent.
func keyExchangeOrigin(t *testing.T, accepts func([]tls.CurveID) bool) (edgeTask, func() [][]tls.CurveID) {
	t.Helper()
	host := privateInterfaceAddress(t)
	listener, err := net.Listen("tcp", net.JoinHostPort(host, "0"))
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	server.Listener.Close()
	server.Listener = listener
	seen := make(chan []tls.CurveID, 8)
	server.TLS = &tls.Config{GetConfigForClient: func(hello *tls.ClientHelloInfo) (*tls.Config, error) {
		seen <- hello.SupportedCurves
		if !accepts(hello.SupportedCurves) {
			_ = hello.Conn.Close()
		}
		return nil, nil
	}}
	server.StartTLS()
	t.Cleanup(server.Close)
	task := edgeTask{Type: "origin_test"}
	task.Payload.Addresses, task.Payload.Allowlist = []string{host}, []string{host + "/32"}
	origin := &task.Payload.Origin
	origin.Host, origin.HostHeader, origin.Scheme, origin.Port = host, "origin.example", "https", listener.Addr().(*net.TCPAddr).Port
	origin.ConnectTimeoutMS, origin.ResponseTimeoutMS = 1000, 3000
	allowOriginPortForTest(t, origin.Port)
	return task, func() (groups [][]tls.CurveID) {
		for len(seen) > 0 {
			groups = append(groups, <-seen)
		}
		return groups
	}
}

func offersHybrid(groups []tls.CurveID) bool { return slices.Contains(groups, tls.X25519MLKEM768) }

func TestAnOriginThatRefusesTheHybridKeyExchangeIsReportedAndStillHealthy(t *testing.T) {
	task, offered := keyExchangeOrigin(t, func(groups []tls.CurveID) bool { return !offersHybrid(groups) })
	result := runOriginTest(task)
	groups := offered()
	if result["status"] != "healthy" || result["key_exchange"] != "classic_only" || result["failure_reason"] != nil {
		t.Fatalf("the test did not fall back: %#v", result)
	}
	if len(groups) != 2 || !offersHybrid(groups[0]) || offersHybrid(groups[1]) {
		t.Fatalf("unexpected first messages: %v", groups)
	}
}

func TestAnOriginThatTakesTheHybridKeyExchangeIsAskedOnce(t *testing.T) {
	task, offered := keyExchangeOrigin(t, func([]tls.CurveID) bool { return true })
	result := runOriginTest(task)
	groups := offered()
	if _, told := result["key_exchange"]; told || result["status"] != "healthy" || len(groups) != 1 {
		t.Fatalf("unexpected result: %#v after %d connections", result, len(groups))
	}
}

func TestARefusedCertificateOrASecondFailureIsNotAKeyExchangeProblem(t *testing.T) {
	task, offered := keyExchangeOrigin(t, func([]tls.CurveID) bool { return true })
	task.Payload.Origin.VerifyTLS = true
	result := runOriginTest(task)
	groups := offered()
	if _, told := result["key_exchange"]; told || result["status"] != "unhealthy" || len(groups) != 1 {
		t.Fatalf("a refused certificate was tried again: %#v after %d connections", result, len(groups))
	}
	task, offered = keyExchangeOrigin(t, func([]tls.CurveID) bool { return false })
	result = runOriginTest(task)
	groups = offered()
	if _, told := result["key_exchange"]; told || result["failure_reason"] != "tls_handshake_failed" || len(groups) != 2 {
		t.Fatalf("unexpected result: %#v after %d connections", result, len(groups))
	}
}

func TestClassicOriginsAreNeverOfferedTheHybridKeyExchange(t *testing.T) {
	for _, set := range []func(*edgeTask){
		func(task *edgeTask) { task.Payload.Origin.KeyExchange = "classic" },
		func(*edgeTask) { t.Setenv("EDGE_TLS_ORIGINS", "classic") },
	} {
		task, offered := keyExchangeOrigin(t, func([]tls.CurveID) bool { return true })
		set(&task)
		result := runOriginTest(task)
		groups := offered()
		if _, told := result["key_exchange"]; told || result["status"] != "healthy" || len(groups) != 1 || offersHybrid(groups[0]) {
			t.Fatalf("unexpected result: %#v, groups %v", result, groups)
		}
	}
}

func TestInternalConnectionsFollowTheirSwitch(t *testing.T) {
	client := func() []tls.CurveID {
		return hubClientFor(hubEndpoint{}, tls.Certificate{}, nil).Transport.(*http.Transport).TLSClientConfig.CurvePreferences
	}
	if groups := client(); groups != nil || (&hub{}).tlsConfig().CurvePreferences != nil {
		t.Fatalf("auto must leave the choice to Go, got %v", groups)
	}
	t.Setenv("EDGE_TLS_INTERNAL", "classic")
	if groups := client(); len(groups) == 0 || offersHybrid(groups) || offersHybrid((&hub{}).tlsConfig().CurvePreferences) {
		t.Fatalf("classic still offers the hybrid key exchange: %v", groups)
	}
	if err := validateKeyExchange(); err != nil {
		t.Fatal(err)
	}
	t.Setenv("EDGE_TLS_INTERNAL", "clasic")
	if validateKeyExchange() == nil {
		t.Fatal("a misspelt value was accepted")
	}
}
