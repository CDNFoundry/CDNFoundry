package main

import (
	"crypto/tls"
	"errors"
	"os"
)

// classicGroups are the key exchange groups without the hybrid one. An empty list leaves the choice to Go, which offers the
// hybrid group beside these.
var classicGroups = []tls.CurveID{tls.X25519, tls.CurveP256, tls.CurveP384, tls.CurveP521}

// internalGroups and originGroups follow the Fleet setting of their direction (docs/operations/key-exchange.md).
func internalGroups() []tls.CurveID { return groupsFor("EDGE_TLS_INTERNAL") }

func originGroups() []tls.CurveID { return groupsFor("EDGE_TLS_ORIGINS") }

func groupsFor(variable string) []tls.CurveID {
	if os.Getenv(variable) == "classic" {
		return classicGroups
	}
	return nil
}

// validateKeyExchange refuses a value nobody documented, so a typing error is not read as `auto`.
func validateKeyExchange() error {
	for _, variable := range []string{"EDGE_TLS_ORIGINS", "EDGE_TLS_INTERNAL"} {
		if value := os.Getenv(variable); value != "" && value != "auto" && value != "classic" {
			return errors.New(variable + " must be auto or classic")
		}
	}
	return nil
}

// groupsForOrigin also honours the setting of one origin.
func groupsForOrigin(setting string) []tls.CurveID {
	if setting == "classic" {
		return classicGroups
	}
	return originGroups()
}

// smallerHelloMayHelp says that the TLS handshake ended before the origin's certificate was judged. Only then can a first
// message without the hybrid key exchange change the result: a refused certificate or a plain HTTP port stays what it is.
func smallerHelloMayHelp(handshake error) bool {
	var refused *tls.CertificateVerificationError
	var record tls.RecordHeaderError
	return handshake != nil && !errors.As(handshake, &refused) && !errors.As(handshake, &record)
}
