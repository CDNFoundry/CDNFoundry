package main

import (
	"crypto/x509"
	"errors"
	"regexp"
	"time"
)

var certificateName = regexp.MustCompile(`^(\*\.)?[A-Za-z0-9]([A-Za-z0-9.-]{0,250}[A-Za-z0-9])?$`)

// describeCertificate says what verification finds in the certificate an origin presented, whether or not this origin is
// verified. It never changes the outcome of the test. The names come from the origin, so only a few plain hostnames pass.
func describeCertificate(result map[string]any, chain []*x509.Certificate, name string, now time.Time) {
	if len(chain) == 0 {
		return
	}
	leaf := chain[0]
	intermediates := x509.NewCertPool()
	for _, certificate := range chain[1:] {
		intermediates.AddCert(certificate)
	}
	_, err := leaf.Verify(x509.VerifyOptions{DNSName: name, Intermediates: intermediates, CurrentTime: now})
	var wrongName x509.HostnameError
	var unknown x509.UnknownAuthorityError
	switch {
	case err == nil:
		result["certificate"] = "valid"
	case now.After(leaf.NotAfter):
		result["certificate"] = "expired"
	case now.Before(leaf.NotBefore):
		result["certificate"] = "not_yet_valid"
	case errors.As(err, &wrongName):
		result["certificate"] = "wrong_name"
	case errors.As(err, &unknown):
		result["certificate"] = "unknown_issuer"
	default:
		result["certificate"] = "invalid"
	}
	result["certificate_expires_at"] = leaf.NotAfter.UTC().Format(time.RFC3339)
	names := []string{}
	for _, candidate := range leaf.DNSNames {
		if len(names) < 5 && certificateName.MatchString(candidate) {
			names = append(names, candidate)
		}
	}
	result["certificate_names"] = names
}
