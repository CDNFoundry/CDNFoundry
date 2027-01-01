package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// A test of an origin says what is wrong with its certificate, and for an unverified origin whether verification would pass.
// The trusted authority is loaded in a fresh process, so the real probe with the real verification runs.
func TestOriginProbeExplainsTheCertificate(t *testing.T) {
	authority, authorityKey := testCA(t)
	path := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: authority.Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	stranger, strangerKey := testCA(t)
	hour := time.Hour
	for _, test := range []struct {
		name, hostname string
		signer         *x509.Certificate
		key            *ecdsa.PrivateKey
		from, to       time.Duration
		want           string
	}{
		{"valid", "example.com", authority, authorityKey, -hour, hour, "valid"},
		{"expired", "example.com", authority, authorityKey, -3 * hour, -hour, "expired"},
		{"not yet valid", "example.com", authority, authorityKey, hour, 3 * hour, "not_yet_valid"},
		{"wrong name", "other.example", authority, authorityKey, -hour, hour, "wrong_name"},
		{"unknown issuer", "example.com", stranger, strangerKey, -hour, hour, "unknown_issuer"},
		{"self-signed", "example.com", nil, nil, -hour, hour, "unknown_issuer"},
	} {
		t.Run(test.name, func(t *testing.T) {
			key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
			template := &x509.Certificate{SerialNumber: big.NewInt(7), Subject: pkix.Name{CommonName: test.hostname}, DNSNames: []string{test.hostname, "<b>not a name</b>"},
				NotBefore: time.Now().Add(test.from), NotAfter: time.Now().Add(test.to), KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
			signer, signerKey := test.signer, test.key
			if signer == nil {
				signer, signerKey = template, key
			}
			der, err := x509.CreateCertificate(rand.Reader, template, signer, &key.PublicKey, signerKey)
			if err != nil {
				t.Fatal(err)
			}
			listener, err := net.Listen("tcp4", "0.0.0.0:0")
			if err != nil {
				t.Fatal(err)
			}
			server := &httptest.Server{Listener: listener, Config: &http.Server{ErrorLog: log.New(io.Discard, "", 0), Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })},
				TLS: &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: key}}}}
			server.StartTLS()
			defer server.Close()
			for _, verify := range []bool{true, false} {
				task := edgeTask{}
				host := privateInterfaceAddress(t)
				origin := &task.Payload.Origin
				task.Payload.Addresses, task.Payload.Allowlist = []string{host}, []string{host + "/32"}
				origin.Host, origin.HostHeader, origin.SNI, origin.Scheme, origin.VerifyTLS = host, "example.com", "example.com", "https", verify
				origin.Port = listener.Addr().(*net.TCPAddr).Port
				origin.ConnectTimeoutMS, origin.ResponseTimeoutMS = 1000, 2000
				payload, err := json.Marshal(task)
				if err != nil {
					t.Fatal(err)
				}
				child := exec.Command(os.Args[0], "-test.run=^TestOriginProbeExplainsTheCertificateChild$", "-test.v")
				child.Env = append(os.Environ(), "SSL_CERT_FILE="+path, "SSL_CERT_DIR="+t.TempDir(), "CDNF_CERTIFICATE_FIXTURE="+string(payload))
				output, err := child.CombinedOutput()
				if err != nil {
					t.Fatalf("%v: %s", err, output)
				}
				_, encoded, _ := strings.Cut(string(output), "RESULT ")
				encoded, _, _ = strings.Cut(encoded, "\n")
				var result struct {
					Status      string   `json:"status"`
					TLSResult   string   `json:"tls_result"`
					Certificate string   `json:"certificate"`
					ExpiresAt   string   `json:"certificate_expires_at"`
					Names       []string `json:"certificate_names"`
				}
				if err := json.Unmarshal([]byte(encoded), &result); err != nil {
					t.Fatalf("%v: %s", err, output)
				}
				healthy := !verify || test.want == "valid"
				if result.Certificate != test.want || (result.Status == "healthy") != healthy || (result.TLSResult == "failed") == healthy {
					t.Errorf("verify=%v: got %+v, want %s", verify, result, test.want)
				}
				if result.ExpiresAt != template.NotAfter.UTC().Format(time.RFC3339) || len(result.Names) != 1 || result.Names[0] != test.hostname {
					t.Errorf("verify=%v: details %+v", verify, result)
				}
			}
		})
	}
}

func TestOriginProbeExplainsTheCertificateChild(t *testing.T) {
	payload := os.Getenv("CDNF_CERTIFICATE_FIXTURE")
	if payload == "" {
		t.Skip("invoked by the certificate fixture in a fresh trust-store process")
	}
	var task edgeTask
	if err := json.Unmarshal([]byte(payload), &task); err != nil {
		t.Fatal(err)
	}
	allowOriginPortForTest(t, task.Payload.Origin.Port)
	encoded, err := json.Marshal(runOriginTest(task))
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout.WriteString("RESULT " + string(encoded) + "\n")
}
