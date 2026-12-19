package main

import (
	"encoding/json"
	"testing"
)

// The envelope below was produced by the control plane's EdgeKeyEnvelope::seal
// for edge "edge-1" and certificate "cert-1", so this test pins PHP/Go interop.
const interopIdentityKey = `-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgAr8lZhEn1dJp8bBU
zV8tWPUDbXaaWktJHAGBMdD5iDyhRANCAARo1XIdlHexdW3x+daDDLNbokoWPMof
lb1VqGdrklchQVl7R9Z+4il33Jcho2YmgbVSW6mlxxMXVqeIeYr6jDaO
-----END PRIVATE KEY-----`

var interopEnvelope = keyEnvelope{
	CertificateID:      "cert-1",
	Algorithm:          "ecdh-p256-hkdf-sha256-aes256gcm",
	EphemeralPublicKey: "BG+djU87HO50kpWClwO2pFcCCA+AWnnjrxCQdYuAAvT1Zt9HAfreMiPmum1n7/P6VmQ5LL2Oy4p9renRcpxdQFY=",
	Nonce:              "82qGEOibh1jcWs2E",
	Ciphertext:         "oJgoIVZS89WF85Tq9onTyAbVqy7L87zX/3H7AX9dnpU8vMOvWSrrQQojB8e5iz3yUIAEgYVP6Xi7SXvxvPH5B1QSgmM0ciweomfnIl5Lmw==",
}

func TestKeyEnvelopeOpensControlPlaneSeal(t *testing.T) {
	key, err := openKeyEnvelope(interopIdentityKey, "edge-1", "cert-1", interopEnvelope)
	if err != nil {
		t.Fatal(err)
	}
	if key != "-----BEGIN PRIVATE KEY-----\nVECTORKEY\n-----END PRIVATE KEY-----" {
		t.Fatalf("unexpected key %q", key)
	}
}

func TestKeyEnvelopeIsBoundToEdgeAndCertificate(t *testing.T) {
	if _, err := openKeyEnvelope(interopIdentityKey, "edge-2", "cert-1", interopEnvelope); err == nil {
		t.Fatal("envelope opened for a different edge")
	}
	other := interopEnvelope
	other.CertificateID = "cert-2"
	if _, err := openKeyEnvelope(interopIdentityKey, "edge-1", "cert-2", other); err == nil {
		t.Fatal("envelope opened for a different certificate")
	}
}

func TestCompileRuntimeServesNoTLSForCertificatesControlDidNotAssign(t *testing.T) {
	domain := json.RawMessage(`{"schema_version":1,"domain":"example.test","revision":1,"pools":["shared-default"],"tls":{"mode":"managed","certificates":[{"id":"base","certificate_pem":"c"}]},"hostnames":[{"hostname":"www.example.test","tls_certificate_id":"base","origin":{"host":"o"}}]}`)
	s := state{Sequence: 1, Domains: map[string]json.RawMessage{"1": domain}}
	_, pools, err := compileRuntime(s, nil)
	if err != nil {
		t.Fatal(err)
	}
	host := pools["shared-default"]["hosts"].(map[string]any)["www.example.test"].(map[string]any)
	if _, present := host["tls"].(map[string]any)["certificate_id"]; present {
		t.Fatal("a host kept a certificate whose key was never delivered")
	}
	if len(pools["shared-default"]["certificates"].(map[string]any)) != 0 {
		t.Fatal("a certificate without a key reached the cell runtime")
	}
	ids, err := requiredCertificateIDs(s)
	if err != nil || len(ids) != 1 || ids[0] != "base" {
		t.Fatalf("unexpected certificate ids %v %v", ids, err)
	}
}

// Produced by the control plane's SharedKeyEpochs and EdgeKeyEnvelope::seal: the shared key sealed to edge "edge-1" as
// "key-epoch-7", and certificate "cert-1" sealed to that shared key. The test pins PHP/Go interop of shared sealing.
var interopEpochEnvelope = keyEnvelope{
	CertificateID: "key-epoch-7", Algorithm: "ecdh-p256-hkdf-sha256-aes256gcm",
	EphemeralPublicKey: "BIW1FD73jvEY6p6nOrHWa71+CPsVWBHpe4za6vd1Y+faVJ+YAEPOIKH7W+B6N7jHfAXlfMyF47zCxZ/0Az3vHy0=", Nonce: "ar4aNF+Y9L5P+RW2", Ciphertext: "kgeB+fBoybI1ai5LBbQJUc5JkQsJWl5dbJ55w2gupuLEVhhcukj41QfxE/ZDCPg4T35P+4727CaUZZMR0rc2HJp2Q14ywOZM0ODLdraIcDEYXGDZrOzG0BqbmLiJk/Mc+2PspAe79nX+C4JZtaEa/QDzLhUrP2bH20wBIyYHWtLx4Q4SNRKyVDPtaFMT/FAnRp5Q7+XEhJstNF/RORmkWrloaGkKnPyzv9jRvOcYAwujvP+8591oYmqGJPKG7NqYNnAPGejMNJX0qAALZKgxrzK9MN0ZcNQ4WDXPi9m7v5TOQ0cjg0/nl34/I0473lScAFQs/jSF1c1RkbzQVJs5i6E=",
}

var interopSharedEnvelope = keyEnvelope{
	CertificateID: "cert-1", Algorithm: "ecdh-p256-hkdf-sha256-aes256gcm",
	EphemeralPublicKey: "BCBDWds0pxKzcSvdhw+TD+ABHKdLJgDFxKYecfXRHn/D+W+k21nq5lah+HzTeD6tfBM2ziAmOcTFNmPi+QqcF6A=", Nonce: "7yEkz94wZMzEs5hB", Ciphertext: "ddSWn4bleRlkq38ZI0cYxrocgGluioczriAl8sUp97aF99xbYDHF7ZVZCBv/sPo+f3MgMk4rG96jNZ8e3lAzkISSzfzFcieJbbSZxyHh7A==",
	Format: "shared", EpochID: 7,
}

func TestSharedKeyEnvelopeOpensThroughTheEpochKey(t *testing.T) {
	epochKey, err := openEnvelope(interopIdentityKey, "edge-1", "key-epoch-7", interopEpochEnvelope)
	if err != nil {
		t.Fatal(err)
	}
	c := &client{epochKeys: map[int]string{7: epochKey}}
	key, err := c.openCertificateKey("cert-1", interopSharedEnvelope)
	if err != nil {
		t.Fatal(err)
	}
	if key != "-----BEGIN PRIVATE KEY-----\nSHAREDKEY\n-----END PRIVATE KEY-----" {
		t.Fatalf("unexpected key %q", key)
	}
	if _, err := c.openCertificateKey("cert-2", interopSharedEnvelope); err == nil {
		t.Fatal("shared envelope opened for a different certificate")
	}
	other := &client{epochKeys: map[int]string{7: interopIdentityKey}}
	if _, err := other.openCertificateKey("cert-1", interopSharedEnvelope); err == nil {
		t.Fatal("shared envelope opened with a key that is not the shared key")
	}
}
