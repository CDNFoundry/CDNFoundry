//go:build cgo

package main

import (
	"errors"
	"fmt"
	"testing"
	"time"
)

func newTestPurgeFollower(t testing.TB, signer purgeSigner) *purgeFollower {
	t.Helper()
	c := &client{dir: t.TempDir(), storeDir: t.TempDir(), storeMapBytes: 64 << 20}
	follower := &purgeFollower{directory: c.storeDir, mapBytes: c.storeMapBytes, limit: defaultPurgeMarkerLimit, keys: []string{signer.public}, failures: map[string]sourceFailure{}}
	if err := c.seedPurges(follower); err != nil {
		t.Fatal(err)
	}
	return follower
}

func storedPurge(t testing.TB, directory, key, domain string) (purgeState, uint64, uint64) {
	t.Helper()
	state, known, url, epoch, err := readPurges(directory, key, domain)
	if err != nil || !known {
		t.Fatalf("no purge state: %v", err)
	}
	return state, url.Sequence, epoch.Sequence
}

func TestPurgeBatchIsWrittenWholeAndSurvivesReopening(t *testing.T) {
	signer := newPurgeSigner(t)
	f := newTestPurgeFollower(t, signer)
	if state, _, _ := storedPurge(t, f.directory, "k", "example.test"); state.Ready {
		t.Fatal("a new store must not be ready before the log was read")
	}
	all := purgeEntry{Sequence: 7, Domain: "example.test", Type: "all", Epoch: 4, At: time.Now().Unix()}
	applied, err := f.apply(purgeBody(signer.batch(0, 0, 0, urlEntry(5, "a", "b"), all)))
	if err != nil || !applied {
		t.Fatalf("apply: %v", err)
	}
	state, url, epoch := storedPurge(t, f.directory, "a", "example.test")
	if state != (purgeState{Ready: true, Sequence: 7}) || url != 5 || epoch != 4 {
		t.Fatalf("state %+v url %d epoch %d", state, url, epoch)
	}
	reopened := &purgeFollower{directory: f.directory, mapBytes: f.mapBytes}
	if err := (&client{dir: t.TempDir()}).seedPurges(reopened); err != nil || reopened.position != 7 || !reopened.ready {
		t.Fatalf("position after restart %d ready %v: %v", reopened.position, reopened.ready, err)
	}
}

func TestAnInvalidPurgeBatchChangesNothing(t *testing.T) {
	signer := newPurgeSigner(t)
	f := newTestPurgeFollower(t, signer)
	if _, err := f.apply(purgeBody(signer.batch(0, 0, 0, urlEntry(5, "a")))); err != nil {
		t.Fatal(err)
	}
	tampered := signer.batch(5, 0, 0, urlEntry(9, "b"))
	tampered.EntriesJSON = `[]`
	for name, batch := range map[string]purgeBatch{
		"tampered": tampered,
		"gap":      signer.batch(8, 0, 0, urlEntry(9, "b")),
		"foreign":  newPurgeSigner(t).batch(5, 0, 0, urlEntry(9, "b")),
	} {
		if _, err := f.apply(purgeBody(batch)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if state, url, _ := storedPurge(t, f.directory, "b", "example.test"); state.Sequence != 5 || url != 0 || f.position != 5 {
		t.Fatalf("an invalid batch moved the store: %+v url %d", state, url)
	}
	// An older batch that overlaps the position is applied only past it, and one wholly behind it is not progress.
	if _, err := f.apply(purgeBody(signer.batch(0, 0, 0, urlEntry(5, "a")))); err != errPurgeNotHeld {
		t.Fatalf("a batch behind the position: %v", err)
	}
	if applied, err := f.apply(purgeBody(signer.batch(2, 0, 0, urlEntry(3, "c"), urlEntry(9, "b")))); err != nil || !applied {
		t.Fatal(err)
	}
	if _, url, _ := storedPurge(t, f.directory, "c", "example.test"); url != 0 {
		t.Fatal("an entry behind the position was applied")
	}
}

func TestAFailedPurgeWriteKeepsThePreviousState(t *testing.T) {
	signer := newPurgeSigner(t)
	f := newTestPurgeFollower(t, signer)
	runtimeStoreFault = func(string) error { return errors.New("injected") }
	_, err := f.apply(purgeBody(signer.batch(0, 0, 0, urlEntry(5, "a"))))
	runtimeStoreFault = nil
	if err == nil {
		t.Fatal("the injected failure was not reported")
	}
	if state, url, _ := storedPurge(t, f.directory, "a", "example.test"); state.Sequence != 0 || url != 0 || f.position != 0 {
		t.Fatalf("a failed write moved the store: %+v", state)
	}
}

func TestAStoreTakesOverThePurgesKeptForTasks(t *testing.T) {
	c := &client{dir: t.TempDir(), storeDir: t.TempDir(), storeMapBytes: 64 << 20}
	if err := c.persistPurge(persistedPurge{PurgeID: 3, Domain: "example.test", Type: "urls", Epoch: 1, Keys: []string{"a"}, At: time.Now().Unix()}); err != nil {
		t.Fatal(err)
	}
	f := &purgeFollower{directory: c.storeDir, mapBytes: c.storeMapBytes, limit: defaultPurgeMarkerLimit}
	if err := c.seedPurges(f); err != nil {
		t.Fatal(err)
	}
	if state, url, _ := storedPurge(t, f.directory, "a", "example.test"); url != 3 || state.Ready || state.Sequence != 0 {
		t.Fatalf("seeded %+v url %d", state, url)
	}
	c.purges = f
	task := edgeTask{Type: "cache_purge"}
	task.Payload.Domain, task.Payload.PurgeType, task.Payload.CacheEpoch, task.Payload.PurgeID, task.Payload.CacheKeys = "example.test", "urls", 1, 8, []string{"b"}
	if result, status := c.runCachePurge(task); status != "succeeded" {
		t.Fatalf("task: %v", result)
	}
	if _, url, _ := storedPurge(t, f.directory, "b", "example.test"); url != 8 {
		t.Fatal("a purge task was not written to the store")
	}
}

func TestExpiredMarkersArePrunedAndAFullStoreRaisesTheFloor(t *testing.T) {
	signer := newPurgeSigner(t)
	f := newTestPurgeFollower(t, signer)
	now := time.Now().Unix()
	old := urlEntry(1, "expired")
	old.At = now - purgeMarkerLifetime - 1
	entries := []purgeEntry{old}
	for sequence := uint64(2); sequence <= 9; sequence++ {
		entries = append(entries, urlEntry(sequence, fmt.Sprintf("key-%d", sequence)))
	}
	if _, err := f.apply(purgeBody(signer.batch(0, 0, 0, entries...))); err != nil {
		t.Fatal(err)
	}
	after, removed := "", 0
	for range 5 {
		next, count, err := prunePurges(f.directory, f.mapBytes, after, now, 3)
		if err != nil {
			t.Fatal(err)
		}
		after, removed = next, removed+count
	}
	if _, url, _ := storedPurge(t, f.directory, "expired", "example.test"); url != 0 || removed != 1 {
		t.Fatalf("pruned %d, expired marker %d", removed, url)
	}
	f.limit = 8
	if _, err := f.apply(purgeBody(signer.batch(9, 0, 0, urlEntry(10, "x")))); err != nil {
		t.Fatal(err)
	}
	// Nine markers over a limit of eight keep the newest six; the floor covers everything removed.
	state, url, _ := storedPurge(t, f.directory, "key-4", "example.test")
	if state.Floor != 4 || url != 0 {
		t.Fatalf("floor %d, removed marker %d", state.Floor, url)
	}
	if _, url, _ := storedPurge(t, f.directory, "x", "example.test"); url != 10 {
		t.Fatal("the newest marker was lost")
	}
}

func TestPurgeSourcesAreTriedInOrder(t *testing.T) {
	signer := newPurgeSigner(t)
	f := newTestPurgeFollower(t, signer)
	batch := purgeBody(signer.batch(0, 0, 0, urlEntry(5, "a")))
	f.sources = []relaySource{&namedSource{scriptedSource{}, "down"}, &namedSource{scriptedSource{responses: []relayResponse{{Status: 200, Body: batch}}}, "up"}}
	f.control = &controlSource{c: &client{}}
	if pause := f.step(t.Context(), "edge", time.Now()); pause != purgeBatchPause || f.position != 5 {
		t.Fatalf("pause %v position %d", pause, f.position)
	}
	if _, down := f.failures["down"]; !down {
		t.Fatal("the failed source was not backed off")
	}
}

type namedSource struct {
	scriptedSource
	label string
}

func (s *namedSource) name() string { return s.label }
