package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"
)

func testCA(t *testing.T) (*x509.Certificate, *ecdsa.PrivateKey) {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	template := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test authority"}, NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(24 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	certificate, _ := x509.ParseCertificate(der)
	return certificate, key
}

func testLeaf(t *testing.T, authority *x509.Certificate, authorityKey *ecdsa.PrivateKey, commonName string, usage x509.ExtKeyUsage) []byte {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	template := &x509.Certificate{SerialNumber: big.NewInt(time.Now().UnixNano()), Subject: pkix.Name{CommonName: commonName}, NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(24 * time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{usage}}
	der, err := x509.CreateCertificate(rand.Reader, template, authority, &key.PublicKey, authorityKey)
	if err != nil {
		t.Fatal(err)
	}
	return der
}

// objectSource is a control region that also serves objects, counting every request.
type objectSource struct {
	*fakeSource
	objects map[string][]byte
	object  int
}

func (s *objectSource) get(ctx context.Context, path string, limit int64) (relayResponse, error) {
	if len(path) > len("/edge/v1/change-log/objects/") && path[:len("/edge/v1/change-log/objects/")] == "/edge/v1/change-log/objects/" {
		s.object++
		if s.down.Load() {
			return relayResponse{}, errors.New("connection refused")
		}
		if body, ok := s.objects[path[len("/edge/v1/change-log/objects/"):]]; ok {
			return relayResponse{Status: 200, Body: body}, nil
		}
		return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
	}
	return s.fakeSource.get(ctx, path, limit)
}

func testHub(t *testing.T, log *testLog, upstream relaySource, cacheBytes int64) *hub {
	t.Helper()
	t.Setenv("EDGE_HUB_CACHE_DIR", t.TempDir())
	t.Setenv("EDGE_HUB_CACHE_MAX_BYTES", strconv.FormatInt(cacheBytes, 10))
	h, err := newHub(testAgent(t, log.public), upstream)
	if err != nil {
		t.Fatal(err)
	}
	return h
}

func TestHubVerifiesCachesAndServesSegmentsAndObjects(t *testing.T) {
	log := newTestLog(t)
	source := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	raw, descriptor, digests := log.next(t, 2)
	source.list, source.segments = []segmentRange{descriptor}, map[uint64][]byte{1: raw}
	for _, digest := range digests {
		source.objects[digest] = nil
	}
	body := []byte("object body")
	sum := sha256.Sum256(body)
	good := hex.EncodeToString(sum[:])
	source.objects[good] = body
	h := testHub(t, log, source, 8<<20)

	progressed, err := h.pollOnce(context.Background())
	if err != nil || !progressed {
		t.Fatalf("poll: %v %v", progressed, err)
	}
	if position := h.position(); position.Sequence != 2 || position.Digest != descriptor.Digest {
		t.Fatalf("unexpected position %+v", position)
	}
	server := httptest.NewServer(h.handler())
	defer server.Close()

	list, _ := http.Get(server.URL + "/edge/v1/change-log/segments?after=0")
	if list.StatusCode != 200 || list.Header.Get("ETag") != `"`+descriptor.Digest+`"` {
		t.Fatalf("list %d %v", list.StatusCode, list.Header)
	}
	empty, _ := http.Get(server.URL + "/edge/v1/change-log/segments?after=2")
	if empty.StatusCode != http.StatusNotModified {
		t.Fatalf("nothing newer must answer 304, got %d", empty.StatusCode)
	}
	served, _ := http.Get(server.URL + "/edge/v1/change-log/segments/1")
	served1, _ := io.ReadAll(served.Body)
	if string(served1) != string(raw) {
		t.Fatal("the hub must serve the exact bytes it verified")
	}
	// An object is read through once and then served from the cache.
	for i := 0; i < 3; i++ {
		response, _ := http.Get(server.URL + "/edge/v1/change-log/objects/" + good)
		read, _ := io.ReadAll(response.Body)
		if response.StatusCode != 200 || string(read) != string(body) {
			t.Fatalf("object %d", response.StatusCode)
		}
	}
	if source.object != 1 {
		t.Fatalf("the cache must absorb repeat requests, upstream saw %d", source.object)
	}
	missing, _ := http.Get(server.URL + "/edge/v1/change-log/segments/99")
	if missing.StatusCode != 404 {
		t.Fatalf("a segment the hub never verified is not served, got %d", missing.StatusCode)
	}
}

func TestHubRefusesAnObjectThatDoesNotMatchItsDigest(t *testing.T) {
	log := newTestLog(t)
	source := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	digest := hex.EncodeToString(make([]byte, 32))
	source.objects[digest] = []byte("forged")
	h := testHub(t, log, source, 8<<20)
	server := httptest.NewServer(h.handler())
	defer server.Close()

	response, _ := http.Get(server.URL + "/edge/v1/change-log/objects/" + digest)
	if response.StatusCode == 200 {
		t.Fatal("a forged object must never be served or cached")
	}
	if _, ok := h.cache.get(objectName(digest)); ok {
		t.Fatal("a forged object must not be cached")
	}
}

func TestHubRefusesATamperedOrBrokenSegmentAndKeepsServingWhatItVerified(t *testing.T) {
	log := newTestLog(t)
	source := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	one, d1, _ := log.next(t, 2)
	two, d2, _ := log.next(t, 2)
	source.list, source.segments = []segmentRange{d1, d2}, map[uint64][]byte{1: one, 3: []byte(string(two[:len(two)-30]) + `"x":1}}`)}
	h := testHub(t, log, source, 8<<20)

	if _, err := h.pollOnce(context.Background()); err == nil {
		t.Fatal("a tampered segment must fail the poll")
	}
	if position := h.position(); position.Sequence != 2 {
		t.Fatalf("the verified prefix stays at 2, got %d", position.Sequence)
	}
	if h.refused.Load() != 1 {
		t.Fatal("the refusal must be counted")
	}
	if _, ok := h.cache.get(segmentName(3)); ok {
		t.Fatal("a refused segment must not be cached")
	}
}

func TestHubKeepsServingWhenTheControlRegionIsDown(t *testing.T) {
	log := newTestLog(t)
	source := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	raw, descriptor, _ := log.next(t, 2)
	source.list, source.segments = []segmentRange{descriptor}, map[uint64][]byte{1: raw}
	h := testHub(t, log, source, 8<<20)
	if _, err := h.pollOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	source.down.Store(true)
	server := httptest.NewServer(h.handler())
	defer server.Close()

	response, _ := http.Get(server.URL + "/edge/v1/change-log/segments/1")
	if response.StatusCode != 200 {
		t.Fatalf("verified segments are served from the cache during an outage, got %d", response.StatusCode)
	}
	uncached, _ := http.Get(server.URL + "/edge/v1/change-log/objects/" + hex.EncodeToString(make([]byte, 32)))
	if uncached.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("an uncached object during an outage is 503, got %d", uncached.StatusCode)
	}
}

func TestHubLongPollWakesOnANewSegmentAndIsBounded(t *testing.T) {
	log := newTestLog(t)
	source := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	h := testHub(t, log, source, 8<<20)
	server := httptest.NewServer(h.handler())
	defer server.Close()
	raw, descriptor, _ := log.next(t, 1)
	source.list, source.segments = []segmentRange{descriptor}, map[uint64][]byte{1: raw}

	done := make(chan int, 1)
	go func() {
		response, err := http.Get(server.URL + "/edge/v1/change-log/segments?after=0&wait=10")
		if err != nil {
			done <- -1
			return
		}
		done <- response.StatusCode
	}()
	time.Sleep(200 * time.Millisecond)
	started := time.Now()
	if _, err := h.pollOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	select {
	case status := <-done:
		if status != 200 || time.Since(started) > 3*time.Second {
			t.Fatalf("the waiting reader must be woken by the new segment, got %d", status)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the long poll was not woken")
	}
}

func TestHubRestartKeepsTheVerifiedIndexAndAnInconsistentOneIsDropped(t *testing.T) {
	log := newTestLog(t)
	source := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	one, d1, _ := log.next(t, 2)
	two, d2, _ := log.next(t, 2)
	source.list, source.segments = []segmentRange{d1, d2}, map[uint64][]byte{1: one, 3: two}
	h := testHub(t, log, source, 8<<20)
	if _, err := h.pollOnce(context.Background()); err != nil {
		t.Fatal(err)
	}
	cacheDir := h.indexPath()

	reopened, err := newHub(testAgent(t, log.public), source)
	if err != nil || reopened.position().Sequence != 4 {
		t.Fatalf("a restarted hub resumes at its verified position: %v %d", err, reopened.position().Sequence)
	}
	if err := atomicJSON(cacheDir, []segmentRange{d2, d1}); err != nil {
		t.Fatal(err)
	}
	corrupt, _ := newHub(testAgent(t, log.public), source)
	if corrupt.position().Sequence != 0 {
		t.Fatal("an index that does not chain must be discarded and rebuilt from the control region")
	}
	_ = fmt.Sprint
}

func TestQueryBoundedNeverExceedsItsLimit(t *testing.T) {
	cases := map[string]int{"": 7, "3": 3, "50": 50, "51": 50, "99999999999": 50, "2147483647": 50, "2147483648": 50, "4294967296": 50, "-1": 7, "x": 7}
	for raw, want := range cases {
		request := httptest.NewRequest(http.MethodGet, "/segments?limit="+raw, nil)
		if got := queryBounded(request, "limit", 7, 50); got != want {
			t.Fatalf("limit=%q gave %d, want %d", raw, got, want)
		}
	}
}

func TestHubStartsFromASnapshotWhenTheLogBeforeItIsGoneAndServesIt(t *testing.T) {
	log := newTestLog(t)
	upstream := &objectSource{fakeSource: newFake("control"), objects: map[string][]byte{}}
	publish(t, log, []*fakeSource{upstream.fakeSource}, 2)
	at := chainPosition{Sequence: log.last, Digest: log.digest}
	publish(t, log, []*fakeSource{upstream.fakeSource}, 1)
	upstream.list = upstream.list[1:]
	document := fmt.Sprintf(`{"version":1,"sequence":%d,"segment_digest":%q,"entries":0,"parts":[]}`, at.Sequence, at.Digest)
	sum := sha256.Sum256([]byte(document))
	digest := hex.EncodeToString(sum[:])
	signature := hex.EncodeToString(ed25519.Sign(log.private, []byte(fmt.Sprintf("change-log-snapshot|%s|%d|%s", digest, at.Sequence, at.Digest))))
	upstream.snapshot = []byte(fmt.Sprintf(`{"digest":%q,"signature":%q,"document":%s}`, digest, signature, document))
	h := testHub(t, log, upstream, 1<<20)

	for range 2 {
		if _, err := h.pollOnce(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if h.position().Sequence != log.last {
		t.Fatalf("the hub must follow from the snapshot: %+v", h.position())
	}
	response := httptest.NewRecorder()
	h.handler().ServeHTTP(response, httptest.NewRequest("GET", snapshotPath, nil))
	if response.Code != 200 || response.Body.String() != string(upstream.snapshot) {
		t.Fatalf("the hub serves the signed list unchanged: %d %s", response.Code, response.Body.String())
	}
	upstream.down.Store(true)
	h.snapshotAt = time.Time{}
	response = httptest.NewRecorder()
	h.handler().ServeHTTP(response, httptest.NewRequest("GET", snapshotPath, nil))
	if response.Code != 200 {
		t.Fatalf("the last verified list is served while the control region is down: %d", response.Code)
	}
}
