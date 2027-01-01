package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"io"
	"math/big"
	"net"
	"net/http"
	"testing"
	"time"
)

func testIdentity(t *testing.T, authority *x509.Certificate, authorityKey *ecdsa.PrivateKey, name string) tls.Certificate {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	template := &x509.Certificate{SerialNumber: big.NewInt(time.Now().UnixNano()), Subject: pkix.Name{CommonName: name}, NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}}
	der, err := x509.CreateCertificate(rand.Reader, template, authority, &key.PublicKey, authorityKey)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
}

// The link between an agent and a hub takes TLS 1.3 and 1.2, never an older suite, and always proves both ends.
func TestHubLinkVersionsSuitesAndCertificates(t *testing.T) {
	authority, authorityKey := testCA(t)
	roots := x509.NewCertPool()
	roots.AddCert(authority)
	identity := testIdentity(t, authority, authorityKey, "hub-1")
	reader := testIdentity(t, authority, authorityKey, "edge-1")

	serve := func(configuration *tls.Config) string {
		listener, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.WriteString(w, tls.VersionName(r.TLS.Version)+" "+r.TLS.PeerCertificates[0].Subject.CommonName)
		}), ErrorLog: nil}
		go func() { _ = server.Serve(tls.NewListener(listener, configuration)) }()
		t.Cleanup(func() { _ = server.Close() })
		return "https://" + listener.Addr().String()
	}
	hubConfig := func(change func(*tls.Config)) *tls.Config {
		h := &hub{roots: roots}
		h.certificate.Store(&identity)
		configuration := h.tlsConfig()
		change(configuration)
		return configuration
	}
	ask := func(url, hubID string, change func(*tls.Config)) (string, error) {
		client := hubClientFor(hubEndpoint{ID: hubID, URL: url}, reader, roots)
		change(client.Transport.(*http.Transport).TLSClientConfig)
		response, err := client.Get(url)
		if err != nil {
			return "", err
		}
		defer response.Body.Close()
		body, err := io.ReadAll(response.Body)
		return string(body), err
	}
	same := func(*tls.Config) {}
	only12 := func(c *tls.Config) { c.MaxVersion = tls.VersionTLS12 }
	only13 := func(c *tls.Config) { c.MinVersion = tls.VersionTLS13 } // A host of an earlier release.

	for _, test := range []struct {
		name        string
		hub, reader func(*tls.Config)
		hubID, want string
	}{
		{"both current", same, same, "hub-1", "TLS 1.3 edge-1"},
		{"the hub's side allows only 1.2", only12, same, "hub-1", "TLS 1.2 edge-1"},
		{"the agent's side allows only 1.2", same, only12, "hub-1", "TLS 1.2 edge-1"},
		{"an earlier agent", same, only13, "hub-1", "TLS 1.3 edge-1"},
		{"an earlier hub", only13, same, "hub-1", "TLS 1.3 edge-1"},
		{"another hub answers on 1.2", only12, same, "hub-2", ""},
		{"no client certificate on 1.2", same, func(c *tls.Config) { only12(c); c.Certificates = nil }, "hub-1", ""},
		{"no client certificate on 1.3", same, func(c *tls.Config) { c.Certificates = nil }, "hub-1", ""},
		{"an agent with a CBC suite only", same, func(c *tls.Config) { only12(c); c.CipherSuites = []uint16{tls.TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA} }, "hub-1", ""},
		{"a hub with a CBC suite only", func(c *tls.Config) { only12(c); c.CipherSuites = []uint16{tls.TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA} }, same, "hub-1", ""},
		{"TLS 1.1", same, func(c *tls.Config) { c.MinVersion, c.MaxVersion = tls.VersionTLS10, tls.VersionTLS11 }, "hub-1", ""},
	} {
		got, err := ask(serve(hubConfig(test.hub)), test.hubID, test.reader)
		if (test.want == "") != (err != nil) || got != test.want {
			t.Errorf("%s: got %q (%v), want %q", test.name, got, err, test.want)
		}
	}
}
