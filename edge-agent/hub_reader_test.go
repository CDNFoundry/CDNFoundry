package main

import (
	"crypto/tls"
	"crypto/x509"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
)

func TestHubRefusesTheIdentityOfADNSNode(t *testing.T) {
	handler := refuseDNSNodes(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	mark, err := url.Parse("urn:cdnfoundry:dns-node")
	if err != nil {
		t.Fatal(err)
	}
	for name, expected := range map[string]struct {
		certificate *x509.Certificate
		status      int
	}{"a PoP": {&x509.Certificate{}, http.StatusOK}, "a DNS node": {&x509.Certificate{URIs: []*url.URL{mark}}, http.StatusForbidden}} {
		for _, path := range []string{"/edge/v1/change-log/segments", "/edge/v1/purge-log"} {
			request := httptest.NewRequest(http.MethodGet, path, nil)
			request.TLS = &tls.ConnectionState{PeerCertificates: []*x509.Certificate{expected.certificate}}
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, request)
			if response.Code != expected.status {
				t.Fatalf("%s got %d for %s", name, response.Code, path)
			}
		}
	}
}
