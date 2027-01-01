package main

import (
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"os"
	"path/filepath"
)

// The identity authority signs the certificate of every host. The control plane names the authorities a host accepts and the
// one that signs new identities, in a document signed with the artifact key this agent already trusts. During a replacement
// it names two, so hubs and agents accept each other while identities move from one to the other. Until a document has
// arrived, EDGE_IDENTITY_CA_CERTIFICATE decides.

const (
	identityAuthoritiesScope = "identity-authorities"
	identityAuthoritiesFile  = "identity-authorities.json"
	maxIdentityAuthorities   = 2
)

type identityAuthorities struct {
	Checksum    string   `json:"checksum"`
	Authorities []string `json:"authorities"`
	// Issuer is the SHA-256 fingerprint of the authority that signs new identities.
	Issuer string `json:"issuer"`

	pool   *x509.CertPool
	issuer *x509.Certificate
}

// parse checks the document and fills the pool: one or two certificates that may sign others, and an issuer among them.
func (a *identityAuthorities) parse() error {
	if len(a.Authorities) == 0 || len(a.Authorities) > maxIdentityAuthorities {
		return errors.New("one or two identity authorities are allowed")
	}
	a.pool, a.issuer = x509.NewCertPool(), nil
	for _, encoded := range a.Authorities {
		block, rest := pem.Decode([]byte(encoded))
		if block == nil || block.Type != "CERTIFICATE" || len(rest) > 0 {
			return errors.New("an identity authority is not one PEM certificate")
		}
		certificate, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			return err
		}
		if !certificate.IsCA {
			return errors.New("an identity authority is not a certificate authority")
		}
		a.pool.AddCert(certificate)
		sum := sha256.Sum256(certificate.Raw)
		if hex.EncodeToString(sum[:]) == a.Issuer {
			a.issuer = certificate
		}
	}
	if a.issuer == nil {
		return errors.New("the issuing identity authority is not in the list")
	}
	return nil
}

func (c *client) identityAuthoritiesPath() string {
	return filepath.Join(c.dir, identityAuthoritiesFile)
}

// heldIdentityAuthorities returns the last accepted document, or nil before the first one.
func (c *client) heldIdentityAuthorities() *identityAuthorities {
	if !c.authoritiesLoaded {
		c.authoritiesLoaded = true
		body, err := os.ReadFile(c.identityAuthoritiesPath())
		if err == nil {
			var stored identityAuthorities
			if json.Unmarshal(body, &stored) == nil && stored.parse() == nil {
				c.authorities = &stored
			}
		}
	}
	return c.authorities
}

// identityRoots is the set a hub checks its readers against and an agent checks hubs against.
func (c *client) identityRoots(path string) (*x509.CertPool, error) {
	if held := c.heldIdentityAuthorities(); held != nil {
		return held.pool, nil
	}
	return loadIdentityCA(path)
}

// identityAuthoritiesChecksum changes whenever the accepted authorities do, so clients built on them are built again.
func (c *client) identityAuthoritiesChecksum() string {
	if held := c.heldIdentityAuthorities(); held != nil {
		return held.Checksum
	}
	return ""
}

// identityFromOtherAuthority reports that the control plane now signs identities with another authority than this one's.
func (c *client) identityFromOtherAuthority() bool {
	held := c.heldIdentityAuthorities()
	if held == nil {
		return false
	}
	block, _ := pem.Decode([]byte(c.id.Certificate))
	if block == nil {
		return false
	}
	certificate, err := x509.ParseCertificate(block.Bytes)
	return err == nil && certificate.CheckSignatureFrom(held.issuer) != nil
}

// syncIdentityAuthorities reads the signed document when it differs from the one held. Anything that cannot be fetched or
// verified keeps the held one. An older control plane has no such document, which leaves the configured certificate in use.
func (c *client) syncIdentityAuthorities() {
	var response struct {
		Unchanged         bool   `json:"unchanged"`
		Encoded           string `json:"encoded_payload"`
		Checksum          string `json:"checksum"`
		Signature         string `json:"signature"`
		ExpiresAt         int64  `json:"expires_at"`
		DeliverySignature string `json:"delivery_signature"`
	}
	checksum := c.identityAuthoritiesChecksum()
	if err := c.request("GET", "/edge/v1/identity-authorities?checksum="+checksum, nil, &response, true); err != nil {
		return
	}
	if response.Unchanged && response.Checksum == checksum && checksum != "" {
		return
	}
	reject := func(err error) {
		logger.Error("identity authorities rejected; the held ones stay", "event", "identity_authorities_rejected", "edge_id", c.id.EdgeID, "error_code", reasonSignatureOrChecksum, "error", err.Error())
	}
	payload, err := c.verifySigned(response.Encoded, response.Checksum, response.Signature, identityAuthoritiesScope, 0, response.ExpiresAt, response.DeliverySignature)
	if err != nil {
		reject(err)
		return
	}
	next := &identityAuthorities{}
	if err := json.Unmarshal(payload, next); err != nil {
		reject(err)
		return
	}
	next.Checksum = response.Checksum
	if err := next.parse(); err != nil {
		reject(err)
		return
	}
	if err := atomicJSON(c.identityAuthoritiesPath(), next); err != nil {
		logger.Error("identity authorities could not be saved", "event", "identity_authorities_not_saved", "edge_id", c.id.EdgeID, "error", err.Error())
		return
	}
	c.authorities = next
	logger.Info("identity authorities updated", "event", "identity_authorities_updated", "edge_id", c.id.EdgeID, "authorities", len(next.Authorities), "issuer", next.Issuer)
}
