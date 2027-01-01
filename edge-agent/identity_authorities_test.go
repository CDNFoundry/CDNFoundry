package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func authorityPEM(certificate *x509.Certificate) string {
	return string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: certificate.Raw}))
}

func authoritiesDocument(t *testing.T, issuer *x509.Certificate, all ...*x509.Certificate) string {
	t.Helper()
	sum := sha256.Sum256(issuer.Raw)
	document := map[string]any{"issuer": hex.EncodeToString(sum[:])}
	list := []string{}
	for _, certificate := range all {
		list = append(list, authorityPEM(certificate))
	}
	document["authorities"] = list
	body, err := json.Marshal(document)
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

// storedIdentity is an agent identity from the given authority, in the form identity.json holds.
func storedIdentity(t *testing.T, authority *x509.Certificate, key *ecdsa.PrivateKey, public any, private *ecdsa.PrivateKey) (string, string) {
	t.Helper()
	template := &x509.Certificate{SerialNumber: authority.SerialNumber, NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(365 * 24 * time.Hour), KeyUsage: x509.KeyUsageDigitalSignature}
	der, err := x509.CreateCertificate(rand.Reader, template, authority, public, key)
	if err != nil {
		t.Fatal(err)
	}
	certificate := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}))
	if private == nil {
		return certificate, ""
	}
	encoded, _ := x509.MarshalPKCS8PrivateKey(private)
	return certificate, string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: encoded}))
}

func TestAnIdentityMovesToTheAuthorityControlNamesAndBack(t *testing.T) {
	control := newFakeControl(t)
	stranger := newFakeControl(t)
	oldCA, oldKey := testCA(t)
	newCA, newKey := testCA(t)
	signer, document, private := oldCA, authoritiesDocument(t, oldCA, oldCA, newCA), control.private
	renewals := 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/edge/v1/identity-authorities":
			serveSignedDocument(w, r, private, identityAuthoritiesScope, document)
		case "/edge/v1/identity/renew":
			renewals++
			var body struct {
				Request string `json:"certificate_request"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			block, _ := pem.Decode([]byte(body.Request))
			request, _ := x509.ParseCertificateRequest(block.Bytes)
			key := oldKey
			if signer == newCA {
				key = newKey
			}
			certificate, _ := storedIdentity(t, signer, key, request.PublicKey, nil)
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]string{"identity_certificate": certificate}})
		default:
			_, _ = w.Write([]byte(`{"data":{}}`))
		}
	}))
	defer server.Close()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	certificate, encoded := storedIdentity(t, oldCA, oldKey, &key.PublicKey, key)
	directory := t.TempDir()
	c := &client{base: server.URL, dir: directory, http: server.Client(), id: identity{EdgeID: "edge-1", Certificate: certificate, PrivateKey: encoded, PublicKey: control.public}}
	pass := func() {
		t.Helper()
		c.syncIdentityAuthorities()
		if err := c.renewIdentityIfDue(time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	signedBy := func(authority *x509.Certificate) bool {
		block, _ := pem.Decode([]byte(c.id.Certificate))
		leaf, err := x509.ParseCertificate(block.Bytes)
		return err == nil && leaf.CheckSignatureFrom(authority) == nil
	}

	pass()
	if renewals != 0 || len(c.heldIdentityAuthorities().Authorities) != 2 {
		t.Fatal("the next authority must be known before any identity comes from it")
	}

	document, private = authoritiesDocument(t, newCA, newCA), stranger.private
	pass()
	if renewals != 0 || len(c.heldIdentityAuthorities().Authorities) != 2 {
		t.Fatal("a document with another signature was accepted")
	}

	signer, document, private = newCA, authoritiesDocument(t, newCA, oldCA, newCA), control.private
	pass()
	pass()
	if renewals != 1 || !signedBy(newCA) {
		t.Fatalf("the identity did not move once: %d renewals", renewals)
	}

	signer, document = oldCA, authoritiesDocument(t, oldCA, oldCA, newCA)
	pass()
	if renewals != 2 || !signedBy(oldCA) {
		t.Fatal("the identity did not go back")
	}

	restarted := &client{dir: directory}
	if held := restarted.heldIdentityAuthorities(); held == nil || held.Checksum != c.authorities.Checksum {
		t.Fatal("the authorities were not kept across a restart")
	}
}

func TestIdentityAuthoritiesThatAreNotUsableAreRefused(t *testing.T) {
	authority, key := testCA(t)
	other, _ := testCA(t)
	third, _ := testCA(t)
	leaf, _ := x509.ParseCertificate(testLeaf(t, authority, key, "edge-1", x509.ExtKeyUsageClientAuth))
	for name, document := range map[string]string{
		"none":                     `{"authorities":[],"issuer":""}`,
		"three":                    authoritiesDocument(t, authority, authority, other, third),
		"an issuer not listed":     authoritiesDocument(t, other, authority),
		"not an authority":         authoritiesDocument(t, leaf, leaf),
		"two in one entry":         `{"authorities":[` + string(jsonText(t, authorityPEM(authority)+authorityPEM(other))) + `],"issuer":"00"}`,
		"something that is no PEM": `{"authorities":["x"],"issuer":"00"}`,
	} {
		var parsed identityAuthorities
		if err := json.Unmarshal([]byte(document), &parsed); err != nil {
			t.Fatal(name, err)
		}
		if parsed.parse() == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func jsonText(t *testing.T, value any) []byte {
	t.Helper()
	body, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return body
}

// A hub accepts readers of both authorities during a replacement and only of the new one after it, without a restart.
func TestAHubChangesTheAuthoritiesItAcceptsWithoutARestart(t *testing.T) {
	oldCA, oldKey := testCA(t)
	newCA, newKey := testCA(t)
	oldPool := x509.NewCertPool()
	oldPool.AddCert(oldCA)
	c := &client{dir: t.TempDir(), authoritiesLoaded: true}
	h := &hub{c: c, roots: oldPool}
	certificate := testIdentity(t, oldCA, oldKey, "hub-1")
	h.certificate.Store(&certificate)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = io.WriteString(w, "ok") })}
	go func() { _ = server.Serve(tls.NewListener(listener, h.tlsConfig())) }()
	defer server.Close()
	url := "https://" + listener.Addr().String()
	// Each reader keeps a session cache, so a resumed session must not outlive the authority it was checked against.
	hubRoots := x509.NewCertPool()
	hubRoots.AddCert(oldCA)
	hubRoots.AddCert(newCA)
	reader := func(authority *x509.Certificate, key *ecdsa.PrivateKey) *http.Client {
		client := hubClientFor(hubEndpoint{ID: "hub-1", URL: url}, testIdentity(t, authority, key, "edge-1"), hubRoots)
		client.Transport.(*http.Transport).TLSClientConfig.ClientSessionCache = tls.NewLRUClientSessionCache(4)
		client.Transport.(*http.Transport).DisableKeepAlives = true
		return client
	}
	before, after := reader(oldCA, oldKey), reader(newCA, newKey)
	answers := func(client *http.Client) bool {
		response, err := client.Get(url)
		if err != nil {
			return false
		}
		_, _ = io.Copy(io.Discard, response.Body)
		_ = response.Body.Close()
		return response.StatusCode == http.StatusOK
	}
	hold := func(document string) {
		t.Helper()
		next := &identityAuthorities{}
		if err := json.Unmarshal([]byte(document), next); err != nil {
			t.Fatal(err)
		}
		if err := next.parse(); err != nil {
			t.Fatal(err)
		}
		next.Checksum = document
		c.authorities = next
		h.refreshTrust()
	}

	if !answers(before) || answers(after) {
		t.Fatal("before a replacement only the configured authority is accepted")
	}
	hold(authoritiesDocument(t, oldCA, oldCA, newCA))
	if !answers(before) || !answers(after) {
		t.Fatal("during a replacement both authorities are accepted")
	}
	hold(authoritiesDocument(t, newCA, newCA))
	if answers(before) || !answers(after) {
		t.Fatal("after a replacement the old authority is still accepted")
	}
}
