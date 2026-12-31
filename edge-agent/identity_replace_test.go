package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	retiredEdgeID = "11111111-2222-3333-4444-555555555555"
	newEdgeID     = "66666666-7777-8888-9999-000000000000"
)

// A role change retires a host's row and enrolls it again under a new ID, while the state volume keeps the old identity.
func changedRole(t *testing.T, status int, answer string) (*client, *string) {
	t.Helper()
	dir := t.TempDir()
	old := identity{EdgeID: retiredEdgeID, Certificate: "old-certificate", PrivateKey: "old-private-key", BootstrapTokenHash: hashToken(strings.Repeat("a", 64))}
	if err := atomicJSON(filepath.Join(dir, "identity.json"), old); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"acks.json", "state/domains/7.json"} {
		if err := os.MkdirAll(filepath.Dir(filepath.Join(dir, name)), 0700); err != nil {
			t.Fatal(err)
		}
		if err := atomicJSON(filepath.Join(dir, name), map[string]int{"sequence": 1}); err != nil {
			t.Fatal(err)
		}
	}
	previous := new(string)
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		*previous, _ = body["previous_edge_id"].(string)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte(answer))
	}))
	t.Cleanup(server.Close)
	t.Setenv("EDGE_ID", newEdgeID)
	t.Setenv("EDGE_BOOTSTRAP_TOKEN", strings.Repeat("b", 64))
	return &client{base: server.URL, dir: dir, http: server.Client()}, previous
}

func TestRetiredIdentityIsReplacedByTheNewEnrollment(t *testing.T) {
	c, previous := changedRole(t, http.StatusCreated, `{"data":{"edge_id":"`+newEdgeID+`","identity_certificate":"new-certificate","signing_public_key":"key","previous_identity_retired":"true"}}`)
	if err := c.loadOrRegister(); err != nil {
		t.Fatal(err)
	}
	var stored identity
	if err := c.readAgentSecret(filepath.Join(c.dir, "identity.json"), &stored); err != nil {
		t.Fatal(err)
	}
	if *previous != retiredEdgeID || stored.EdgeID != newEdgeID || stored.Certificate != "new-certificate" {
		t.Fatalf("identity not replaced: asked about %q, holds %q", *previous, stored.EdgeID)
	}
	for _, name := range []string{"acks.json", "state/domains/7.json"} {
		if _, err := os.Stat(filepath.Join(c.dir, name)); !os.IsNotExist(err) {
			t.Fatalf("%s of the retired identity was kept", name)
		}
	}
}

func TestIdentityThatWasNotConfirmedRetiredIsKept(t *testing.T) {
	for name, answer := range map[string]struct {
		status int
		body   string
	}{
		"the control plane refuses":  {http.StatusConflict, `{"message":"still active"}`},
		"the control plane is older": {http.StatusCreated, `{"data":{"edge_id":"` + newEdgeID + `","identity_certificate":"new-certificate","signing_public_key":"key"}}`},
	} {
		t.Run(name, func(t *testing.T) {
			c, _ := changedRole(t, answer.status, answer.body)
			if err := c.loadOrRegister(); err == nil {
				t.Fatal("an unconfirmed replacement was accepted")
			}
			var stored identity
			if err := c.readAgentSecret(filepath.Join(c.dir, "identity.json"), &stored); err != nil || stored.EdgeID != retiredEdgeID {
				t.Fatalf("the previous identity was lost: %v %q", err, stored.EdgeID)
			}
			if _, err := os.Stat(filepath.Join(c.dir, "acks.json")); err != nil {
				t.Fatal("state of the previous identity was removed")
			}
		})
	}
}
