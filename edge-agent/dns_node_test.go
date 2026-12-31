package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestDNSNodeReportsItsZonesOnItsOwnHeartbeat(t *testing.T) {
	var paths []string
	var heartbeat map[string]any
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		if r.URL.Path == "/edge/v1/dns/heartbeat" {
			body, _ := io.ReadAll(r.Body)
			_ = json.Unmarshal(body, &heartbeat)
			_, _ = w.Write([]byte(`{"data":{"accepted":true}}`))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer server.Close()
	c := &client{base: server.URL, dir: t.TempDir(), http: server.Client(), dnsAPIURL: "http://127.0.0.1:1", dnsHTTP: &http.Client{Timeout: time.Second}}

	if err := c.syncDNSNode(); err != nil {
		t.Fatal(err)
	}
	dns, _ := heartbeat["dns"].(map[string]any)
	if dns == nil || dns["cursor"] != float64(0) || !strings.Contains(dns["error"].(string), "404") {
		t.Fatalf("unexpected report: %v", heartbeat)
	}
	for _, path := range paths {
		if path == "/edge/v1/heartbeat" || strings.HasPrefix(path, "/edge/v1/config") {
			t.Fatalf("a DNS node called a PoP endpoint: %s", path)
		}
	}
}
