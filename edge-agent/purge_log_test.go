package main

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

type purgeSigner struct {
	public  string
	private ed25519.PrivateKey
}

func newPurgeSigner(t testing.TB) purgeSigner {
	t.Helper()
	public, private, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	return purgeSigner{hex.EncodeToString(public), private}
}

func (s purgeSigner) batch(after, floor, head uint64, entries ...purgeEntry) purgeBatch {
	if entries == nil {
		entries = []purgeEntry{}
	}
	body, _ := json.Marshal(entries)
	sum := sha256.Sum256(body)
	batch := purgeBatch{EntriesJSON: string(body), After: after, Count: len(entries), Floor: floor, Last: floor, Digest: hex.EncodeToString(sum[:])}
	if len(entries) > 0 {
		batch.First, batch.Last = entries[0].Sequence, entries[len(entries)-1].Sequence
	}
	batch.Head = max(head, batch.Last)
	message := fmt.Sprintf("purge-log|%d|%d|%d|%d|%d|%s", batch.After, batch.First, batch.Last, batch.Count, batch.Floor, batch.Digest)
	batch.Signature = hex.EncodeToString(ed25519.Sign(s.private, []byte(message)))
	return batch
}

func purgeBody(batch purgeBatch) []byte {
	body, _ := json.Marshal(map[string]any{"data": batch, "key_rotation": nil})
	return body
}

func urlEntry(sequence uint64, keys ...string) purgeEntry {
	return purgeEntry{Sequence: sequence, Domain: "example.test", Type: "urls", Epoch: 1, Keys: keys, At: time.Now().Unix()}
}

func TestVerifyPurgeBatchRefusesWhatWasNotSigned(t *testing.T) {
	signer := newPurgeSigner(t)
	valid := signer.batch(4, 0, 0, urlEntry(5, "https|example.test|/a"), urlEntry(9, "https|example.test|/b"))
	if entries, err := verifyPurgeBatch(valid, []string{signer.public}); err != nil || len(entries) != 2 {
		t.Fatalf("a signed batch must verify: %v", err)
	}
	tampered := func(change func(*purgeBatch)) purgeBatch { batch := valid; change(&batch); return batch }
	for name, batch := range map[string]purgeBatch{
		"entries changed":  tampered(func(b *purgeBatch) { b.EntriesJSON += " " }),
		"range changed":    tampered(func(b *purgeBatch) { b.After = 3 }),
		"floor added":      tampered(func(b *purgeBatch) { b.Floor = 100 }),
		"another key":      newPurgeSigner(t).batch(4, 0, 0, urlEntry(5, "k")),
		"out of order":     signer.batch(4, 0, 0, urlEntry(9, "k"), urlEntry(5, "k")),
		"before the range": signer.batch(9, 0, 0, urlEntry(5, "k")),
		"no keys":          signer.batch(4, 0, 0, urlEntry(5)),
		"key too long":     signer.batch(4, 0, 0, urlEntry(5, string(make([]byte, 4097)))),
		"empty":            signer.batch(4, 0, 0),
	} {
		if _, err := verifyPurgeBatch(batch, []string{signer.public}); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if _, err := verifyPurgeBatch(signer.batch(4, 20, 0), []string{signer.public}); err != nil {
		t.Fatalf("a floor alone is a valid batch: %v", err)
	}
}

// A hub serves the batch it verified to any reader it covers, and says so when it cannot.
func TestHubServesThePurgeBatchesItHoldsAndRefusesToGuess(t *testing.T) {
	signer := newPurgeSigner(t)
	first := signer.batch(3, 0, 0, urlEntry(5, "k1"), urlEntry(8, "k2"))
	second := signer.batch(8, 0, 0, urlEntry(9, "k3"))
	upstream := &scriptedSource{responses: []relayResponse{
		{Status: 200, Body: purgeBody(signer.batch(0, 0, 3, urlEntry(1, "old")))},
		{Status: 200, Body: purgeBody(first)},
		{Status: 200, Body: purgeBody(second)},
		{Status: 200, Body: purgeBody(newPurgeSigner(t).batch(9, 0, 0, urlEntry(12, "forged")))},
	}}
	h := &hub{c: &client{id: identity{PublicKey: signer.public}}, upstream: upstream, purges: newHubPurgeLog()}
	for index := range 3 {
		if err := h.pollPurges(context.Background()); err != nil {
			t.Fatalf("poll %d: %v", index, err)
		}
	}
	if err := h.pollPurges(context.Background()); err == nil {
		t.Fatal("a batch with a foreign signature must not be held")
	}
	if upstream.paths[1] != purgeLogPath(3, purgeHubWait, purgeBatchLimit) {
		t.Fatalf("the hub must start at the head, asked %s", upstream.paths[1])
	}
	get := func(after uint64) (int, purgeBatch) {
		recorder := httptest.NewRecorder()
		h.servePurges(recorder, httptest.NewRequest(http.MethodGet, purgeLogPath(after, 0, 1000), nil))
		var response purgeResponse
		var batch purgeBatch
		if recorder.Code == 200 {
			_ = json.Unmarshal(recorder.Body.Bytes(), &response)
			_ = json.Unmarshal(response.Data, &batch)
		}
		return recorder.Code, batch
	}
	for _, position := range []uint64{3, 5} {
		if code, batch := get(position); code != 200 || batch != first {
			t.Fatalf("position %d: code %d batch %+v", position, code, batch)
		}
	}
	if code, batch := get(8); code != 200 || batch != second {
		t.Fatalf("position 8: %d", code)
	}
	for position, want := range map[uint64]int{9: 304, 1: 404, 40: 404} {
		if code, _ := get(position); code != want {
			t.Errorf("position %d: code %d, want %d", position, code, want)
		}
	}
	h.purges.heard = time.Now().Add(-2 * hubPurgeStaleAfter)
	if code, _ := get(9); code != http.StatusServiceUnavailable {
		t.Errorf("a hub cut off from the control region must not say nothing is new: %d", code)
	}
}

type scriptedSource struct {
	responses []relayResponse
	paths     []string
}

func (s *scriptedSource) name() string { return "scripted" }

func (s *scriptedSource) get(_ context.Context, path string, _ int64) (relayResponse, error) {
	s.paths = append(s.paths, path)
	if len(s.responses) == 0 {
		return relayResponse{}, &httpStatusError{Status: "503", Code: 503}
	}
	next := s.responses[0]
	s.responses = s.responses[1:]
	return next, nil
}
