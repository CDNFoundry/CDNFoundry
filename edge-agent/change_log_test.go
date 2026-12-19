package main

import (
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type testLog struct {
	public  string
	private ed25519.PrivateKey
	last    uint64
	digest  string
}

func newTestLog(t *testing.T) *testLog {
	t.Helper()
	public, private, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	return &testLog{public: hex.EncodeToString(public), private: private}
}

// next cuts the next signed segment of n entries, chained to the previous one, like the control plane does.
func (l *testLog) next(t *testing.T, n int) ([]byte, segmentRange, []string) {
	t.Helper()
	first := l.last + 1
	var entries []string
	var digests []string
	for i := 0; i < n; i++ {
		sum := sha256.Sum256([]byte(fmt.Sprintf("object-%d", first+uint64(i))))
		digest := hex.EncodeToString(sum[:])
		digests = append(digests, digest)
		entries = append(entries, fmt.Sprintf(`{"digest":"%s","key":"k%d","kind":"domain","previous_digest":null,"sequence":%d,"tombstone":false}`, digest, first+uint64(i), first+uint64(i)))
	}
	last := first + uint64(n) - 1
	previous := "null"
	if l.digest != "" {
		previous = `"` + l.digest + `"`
	}
	document := fmt.Sprintf(`{"entries":[%s],"first_sequence":%d,"last_sequence":%d,"previous_digest":%s,"version":1}`, strings.Join(entries, ","), first, last, previous)
	sum := sha256.Sum256([]byte(document))
	digest := hex.EncodeToString(sum[:])
	signature := hex.EncodeToString(ed25519.Sign(l.private, segmentMessage(digest, first, last, strings.Trim(previous, `"null`))))
	if l.digest == "" {
		signature = hex.EncodeToString(ed25519.Sign(l.private, segmentMessage(digest, first, last, "")))
	} else {
		signature = hex.EncodeToString(ed25519.Sign(l.private, segmentMessage(digest, first, last, l.digest)))
	}
	raw := fmt.Sprintf(`{"digest":"%s","signature":"%s","document":%s}`, digest, signature, document)
	descriptor := segmentRange{First: first, Last: last, Digest: digest, Previous: l.digest}
	l.last, l.digest = last, digest
	return []byte(raw), descriptor, digests
}

func testAgent(t *testing.T, public string) *client {
	t.Helper()
	return &client{dir: t.TempDir(), id: identity{EdgeID: "test", PublicKey: public}}
}

func TestVerifiedSegmentChainsFromTheFirst(t *testing.T) {
	log := newTestLog(t)
	c := testAgent(t, log.public)
	one, _, objects := log.next(t, 3)
	two, _, _ := log.next(t, 2)

	first, err := c.verifySegmentSigned(one)
	if err != nil {
		t.Fatal(err)
	}
	if first.First != 1 || first.Last != 3 || len(first.ObjectDigests) != 3 || first.ObjectDigests[0] != objects[0] {
		t.Fatalf("unexpected summary %+v", first)
	}
	if err := checkChain(chainPosition{}, first.segmentRange); err != nil {
		t.Fatal(err)
	}
	second, err := c.verifySegmentSigned(two)
	if err != nil {
		t.Fatal(err)
	}
	if err := checkChain(chainPosition{Sequence: first.Last, Digest: first.Digest}, second.segmentRange); err != nil {
		t.Fatal(err)
	}
}

func TestSegmentSignedByAnotherKeyIsRefused(t *testing.T) {
	log, other := newTestLog(t), newTestLog(t)
	raw, _, _ := other.next(t, 2)
	if _, err := testAgent(t, log.public).verifySegmentSigned(raw); err == nil || !strings.Contains(err.Error(), "signature") {
		t.Fatalf("expected a signature refusal, got %v", err)
	}
}

func TestTamperedDocumentIsRefusedBeforeItsSignatureIsTrusted(t *testing.T) {
	log := newTestLog(t)
	raw, _, _ := log.next(t, 2)
	tampered := []byte(strings.Replace(string(raw), `"key":"k1"`, `"key":"evil"`, 1))
	if _, err := testAgent(t, log.public).verifySegmentSigned(tampered); err == nil || !strings.Contains(err.Error(), "digest") {
		t.Fatalf("expected a digest refusal, got %v", err)
	}
}

func TestSegmentWithARewrittenRangeIsRefused(t *testing.T) {
	log := newTestLog(t)
	raw, _, _ := log.next(t, 2)
	var envelope segmentEnvelope
	_ = json.Unmarshal(raw, &envelope)
	// Re-sign nothing: change the range in the document and fix its digest, which a forger can do. The signature then fails.
	document := strings.Replace(string(envelope.Document), `"last_sequence":2`, `"last_sequence":9`, 1)
	sum := sha256.Sum256([]byte(document))
	forged := fmt.Sprintf(`{"digest":"%s","signature":"%s","document":%s}`, hex.EncodeToString(sum[:]), envelope.Signature, document)
	if _, err := testAgent(t, log.public).verifySegmentSigned([]byte(forged)); err == nil {
		t.Fatal("a forged range must not verify")
	}
}

func TestBrokenChainIsRefused(t *testing.T) {
	log := newTestLog(t)
	c := testAgent(t, log.public)
	one, _, _ := log.next(t, 2)
	skipped, _, _ := log.next(t, 2)
	three, _, _ := log.next(t, 2)
	first, _ := c.verifySegmentSigned(one)
	third, err := c.verifySegmentSigned(three)
	if err != nil {
		t.Fatal(err)
	}
	_ = skipped
	position := chainPosition{Sequence: first.Last, Digest: first.Digest}
	if err := checkChain(position, third.segmentRange); err == nil || !strings.Contains(err.Error(), "chain is broken") {
		t.Fatalf("a missing segment must break the chain, got %v", err)
	}
	if err := checkChain(position, segmentRange{First: 1, Last: 2, Digest: first.Digest, Previous: first.Digest}); err == nil {
		t.Fatal("an overlapping segment must be refused")
	}
	if err := checkChain(chainPosition{}, third.segmentRange); err == nil {
		t.Fatal("a reader with nothing verified needs the first segment, which names no predecessor")
	}
}

func TestMalformedSegmentsAreRefused(t *testing.T) {
	log := newTestLog(t)
	c := testAgent(t, log.public)
	for name, raw := range map[string]string{
		"empty":    "",
		"not json": "{",
		"bad hash": `{"digest":"zz","signature":"","document":{}}`,
		"no entry": `{"digest":"` + hex.EncodeToString(make([]byte, 32)) + `","signature":"","document":{}}`,
	} {
		if _, err := c.verifySegmentSigned([]byte(raw)); err == nil {
			t.Fatalf("%s must be refused", name)
		}
	}
	if _, err := c.verifySegmentSigned(make([]byte, maxSegmentBytes+1)); err == nil {
		t.Fatal("an oversized segment must be refused")
	}
}

func TestObjectMustMatchItsDigest(t *testing.T) {
	sum := sha256.Sum256([]byte("body"))
	digest := hex.EncodeToString(sum[:])
	if err := verifyObject(digest, []byte("body")); err != nil {
		t.Fatal(err)
	}
	if err := verifyObject(digest, []byte("other")); err == nil {
		t.Fatal("a different body must be refused")
	}
}

func TestHubListParsing(t *testing.T) {
	a, b := "0a1b2c3d-0000-4000-8000-000000000001", "0a1b2c3d-0000-4000-8000-000000000002"
	hubs, err := parseHubs(a + "=https://hub-a.example.test:8443," + b + "=https://hub-b.example.test")
	if err != nil || len(hubs) != 2 || hubs[0].ID != a || hubs[1].URL != "https://hub-b.example.test" {
		t.Fatalf("unexpected %v %v", hubs, err)
	}
	for _, bad := range []string{a + "=http://insecure.example.test", "not-a-uuid=https://x.example.test", a + "=https://x.example.test/path?q=1", a + "=https://u:p@x.example.test",
		a + "=https://x.example.test," + a + "=https://y.example.test", a + "=https://x.example.test," + b + "=https://y.example.test,0a1b2c3d-0000-4000-8000-000000000003=https://z.example.test"} {
		if _, err := parseHubs(bad); err == nil {
			t.Fatalf("%q must be refused", bad)
		}
	}
	if hubs, err := parseHubs(""); err != nil || len(hubs) != 0 {
		t.Fatal("an empty list disables following")
	}
}

func TestHubCertificateMustBeFromTheAuthorityAndNameTheHub(t *testing.T) {
	authority, authorityKey := testCA(t)
	roots := x509.NewCertPool()
	roots.AddCert(authority)
	hubID := "0a1b2c3d-0000-4000-8000-000000000001"
	good := testLeaf(t, authority, authorityKey, hubID, x509.ExtKeyUsageClientAuth)
	if err := verifyHubCertificate([][]byte{good}, hubID, roots, time.Now()); err != nil {
		t.Fatalf("the hub's own certificate must verify: %v", err)
	}
	if err := verifyHubCertificate([][]byte{good}, "0a1b2c3d-0000-4000-8000-000000000002", roots, time.Now()); err == nil {
		t.Fatal("another host's certificate must be refused")
	}
	otherCA, otherKey := testCA(t)
	if err := verifyHubCertificate([][]byte{testLeaf(t, otherCA, otherKey, hubID, x509.ExtKeyUsageClientAuth)}, hubID, roots, time.Now()); err == nil {
		t.Fatal("a certificate from another authority must be refused")
	}
	if err := verifyHubCertificate([][]byte{good}, hubID, roots, time.Now().Add(400*24*time.Hour)); err == nil {
		t.Fatal("an expired certificate must be refused")
	}
}

func TestPositionSurvivesARestart(t *testing.T) {
	log := newTestLog(t)
	c := testAgent(t, log.public)
	c.changeLog = changeLogFollower{hubs: []hubEndpoint{{ID: "x"}}, failures: map[string]sourceFailure{}}
	raw, descriptor, _ := log.next(t, 2)
	source := &fakeSource{label: "control", segments: map[uint64][]byte{1: raw}, list: []segmentRange{descriptor}}
	if err := c.followFrom(source, time.Second); err != nil {
		t.Fatal(err)
	}
	restarted := &client{dir: c.dir, id: c.id, changeLog: changeLogFollower{hubs: []hubEndpoint{{ID: "x"}}}}
	if sequence, ok := restarted.changeLogVerifiedSequence(); !ok || sequence != 2 {
		t.Fatalf("expected verified sequence 2, got %d", sequence)
	}
	if _, err := os.Stat(filepath.Join(c.dir, changeLogPositionFile)); err != nil {
		t.Fatal(err)
	}
}
