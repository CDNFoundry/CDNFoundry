package main

import (
	"bytes"
	"net"
	"strings"
	"testing"
	"time"
)

// The gateway reads the first bytes of every client connection before it knows who the client is. These fuzz
// tests feed those parsers arbitrary input and check that they never panic, never read past the input, and only
// ever return a hostname that is already in canonical form. `go test` runs the seeds; `go test -fuzz=FuzzName`
// explores further.

func FuzzClientHelloSNI(f *testing.F) {
	record := capturedClientHello(f, "www.example.test")
	f.Add(record[5:])
	f.Add([]byte{1, 0, 0, 0})
	f.Add([]byte{})
	f.Fuzz(func(t *testing.T, data []byte) {
		name, err := clientHelloSNI(data)
		if err == nil && canonicalHostname(name) != name {
			t.Fatalf("returned a non-canonical name %q", name)
		}
	})
}

func FuzzReadClientHello(f *testing.F) {
	record := capturedClientHello(f, "edge.example.test")
	f.Add(record)
	f.Add(reframe(record, 64))
	f.Add([]byte{22, 3, 1, 0, 1, 1})
	f.Fuzz(func(t *testing.T, input []byte) {
		name, raw, err := readHelloFrom(t, input)
		if err != nil {
			return
		}
		if canonicalHostname(name) != name {
			t.Fatalf("returned a non-canonical name %q", name)
		}
		if !bytes.HasPrefix(input, raw) {
			t.Fatal("the replay prefix is not the bytes the client sent")
		}
	})
}

func FuzzReadHTTP(f *testing.F) {
	f.Add([]byte("GET / HTTP/1.1\r\nHost: www.example.test\r\n\r\n"))
	f.Add([]byte("GET / HTTP/1.1\r\nHost: [2001:db8::1]:80\r\nAccept: text/html\r\n\r\nbody"))
	f.Add([]byte("GET / HTTP/1.1\r\nHost: a.test\r\nHost: b.test\r\n\r\n"))
	f.Fuzz(func(t *testing.T, input []byte) {
		server, client := net.Pipe()
		defer server.Close()
		go func() { _, _ = client.Write(input); _ = client.Close() }()
		_ = server.SetDeadline(time.Now().Add(2 * time.Second))
		host, raw, err := readHTTP(server)
		if err != nil {
			return
		}
		if host == "" || canonicalHostname(host) != host {
			t.Fatalf("returned a non-canonical host %q", host)
		}
		if !bytes.HasPrefix(input, raw) {
			t.Fatal("the forwarded bytes are not the bytes the client sent")
		}
	})
}

func FuzzCanonicalHostname(f *testing.F) {
	for _, seed := range []string{"www.example.test", "EXAMPLE.test", "-bad.test", "a..b", "xn--bcher-kva.test", " a.test"} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, value string) {
		name := canonicalHostname(value)
		if name == "" {
			return
		}
		if canonicalHostname(name) != name || len(name) > 253 || name != strings.ToLower(name) {
			t.Fatalf("canonicalHostname(%q) = %q is not stable", value, name)
		}
	})
}

func FuzzMisdirectedAnswer(f *testing.F) {
	f.Add([]byte("GET / HTTP/1.1\r\nHost: a.test\r\nAccept: text/html\r\n\r\n"))
	f.Add([]byte("HEAD / HTTP/1.1\r\n\r\n"))
	f.Add([]byte{})
	f.Fuzz(func(t *testing.T, request []byte) {
		answer := misdirectedAnswer(request)
		if !bytes.HasPrefix(answer, []byte(misdirectedHead)) {
			t.Fatal("the answer does not start with the 421 status")
		}
	})
}
