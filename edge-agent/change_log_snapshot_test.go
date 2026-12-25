//go:build cgo

package main

import (
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// takeSnapshot lists the live objects at the last segment and signs the list, as the control plane does.
func (f *logFixture) takeSnapshot(partSize int) {
	f.t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	var parts []snapshotPart
	var batch [][]any
	total := 0
	store := func() {
		if len(batch) == 0 {
			return
		}
		body, _ := json.Marshal(map[string]any{"version": 1, "entries": batch})
		sum := sha256.Sum256(body)
		digest := hex.EncodeToString(sum[:])
		f.objects[digest] = body
		parts = append(parts, snapshotPart{Digest: digest, Entries: len(batch)})
		total += len(batch)
		batch = nil
	}
	for _, id := range sortedKeys(f.state) {
		held := f.state[id]
		batch = append(batch, []any{held.sequence, held.kind, held.key, held.digest})
		if len(batch) == partSize {
			store()
		}
	}
	store()
	document, _ := json.Marshal(snapshotDocument{Version: 1, Sequence: f.last, SegmentDigest: f.digest, Entries: total, Parts: parts})
	sum := sha256.Sum256(document)
	digest := hex.EncodeToString(sum[:])
	signature := hex.EncodeToString(ed25519.Sign(f.private, []byte(fmt.Sprintf("change-log-snapshot|%s|%d|%s", digest, f.last, f.digest))))
	f.snapshot = []byte(fmt.Sprintf(`{"digest":%q,"signature":%q,"document":%s}`, digest, signature, document))
}

// prune drops every published segment, as retention does below a snapshot.
func (f *logFixture) prune() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.list, f.segments = nil, map[uint64][]byte{}
}

func snapshotDomains(defaults map[string]any, count int) ([]domainFixture, []logChange) {
	var domains []domainFixture
	var changes []logChange
	for index := range count {
		d := domainFixture{Name: fmt.Sprintf("d%d.test", index), ID: index + 1, Hostnames: []string{fmt.Sprintf("www.d%d.test", index)}, Origin: "origin-a", Inherits: index%2 == 0}
		if index%3 == 0 {
			d.Certificate = fmt.Sprintf("cert-%d", index)
		}
		domains = append(domains, d)
		changes = append(changes, d.split(defaults)...)
	}
	return domains, changes
}

func TestANewAgentStartsFromTheSnapshotAndReadsWhatFollows(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	domains, changes := snapshotDomains(defaults, 12)
	fixture.cut(changes...)
	fixture.takeSnapshot(5)
	at := fixture.last
	// The segments the snapshot stands for are gone, and one change follows it.
	fixture.prune()
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-after", false)})
	c := agentWithLog(t, fixture)
	s := artifactState(t, defaults, 3, domains...)
	c.noteAssignments(s)

	c.followChangeLog(time.Now())

	if got := c.logApply.applier.position(); got.Sequence != fixture.last || got.Digest != fixture.digest || at >= got.Sequence {
		t.Fatalf("the snapshot and the segment after it must be applied: %+v", got)
	}
	for _, d := range domains {
		if _, ok := heldDomain(t, c.logApply.applier, d.Name); !ok {
			t.Fatalf("%s is not held after the snapshot", d.Name)
		}
	}
	effective := c.effectiveState(s)
	if report := c.logApply.report; report.Invalid != 0 || report.Missing != 0 || report.LogAhead+report.ArtifactAhead+report.Equal != 12 {
		t.Fatalf("every domain must be comparable: %+v", report)
	}
	if _, _, err := compileRuntime(effective, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(c.logApply.applier.directory + ".next"); !os.IsNotExist(err) {
		t.Fatal("the loaded store must have replaced the old one")
	}
}

func TestABadSnapshotKeepsTheStateAndTheSegmentsAreReadAsBefore(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	for name, break_ := range map[string]func(f *logFixture){
		"a forged signature": func(f *logFixture) {
			other := newLogFixture(f.t)
			other.state, other.last, other.digest = f.state, f.last, f.digest
			other.takeSnapshot(5)
			f.snapshot = other.snapshot
		},
		"a changed part": func(f *logFixture) {
			var envelope segmentEnvelope
			var document snapshotDocument
			_ = json.Unmarshal(f.snapshot, &envelope)
			_ = json.Unmarshal(envelope.Document, &document)
			f.objects[document.Parts[1].Digest] = []byte(`{"version":1,"entries":[]}`)
		},
		"a missing part": func(f *logFixture) {
			var envelope segmentEnvelope
			var document snapshotDocument
			_ = json.Unmarshal(f.snapshot, &envelope)
			_ = json.Unmarshal(envelope.Document, &document)
			delete(f.objects, document.Parts[0].Digest)
		},
		"not JSON": func(f *logFixture) { f.snapshot = []byte("<html>") },
	} {
		t.Run(name, func(t *testing.T) {
			fixture := newLogFixture(t)
			_, changes := snapshotDomains(defaults, 6)
			fixture.cut(changes...)
			fixture.takeSnapshot(5)
			break_(fixture)
			c := agentWithLog(t, fixture)
			c.followChangeLog(time.Now())
			// The snapshot was refused and the log was read from its first segment, as without snapshots.
			if got := c.logApply.applier.position(); got.Sequence != fixture.last {
				t.Fatalf("the segments must still be applied: %+v", got)
			}
			if c.changeLog.snapshotFailures != 1 || !c.changeLog.snapshotRetryAt.After(time.Now()) {
				t.Fatalf("a refused snapshot is left alone for a while: %d", c.changeLog.snapshotFailures)
			}
		})
	}
}

func TestAFarBehindAgentKeepsItsStoreUntilTheSnapshotLoadsCompletely(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(d.split(defaults)...)
	c := agentWithLog(t, fixture)
	s := artifactState(t, defaults, 1, d)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	before := c.logApply.applier.position()

	// The agent is away while the domain goes, another one comes, and retention removes what it had not read.
	fixture.cut(logChange{Kind: kindDomain, Key: "one.test"})
	two := domainFixture{Name: "two.test", ID: 2, Hostnames: []string{"www.two.test"}, Origin: "origin-b", Inherits: true}
	fixture.cut(two.split(defaults)...)
	fixture.takeSnapshot(3)
	fixture.prune()
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-later", false)})
	c.noteAssignments(artifactState(t, defaults, 2, two))

	logApplyFault = func(string) error { return fmt.Errorf("disk full") }
	c.followChangeLog(time.Now())
	logApplyFault = nil
	if got := c.logApply.applier.position(); got != before {
		t.Fatalf("a snapshot that does not load must leave the store: %+v", got)
	}
	if _, ok := heldDomain(t, c.logApply.applier, "one.test"); !ok {
		t.Fatal("the previous record must still be held")
	}

	c.changeLog.snapshotRetryAt, c.changeLog.failures = time.Time{}, map[string]sourceFailure{}
	c.followChangeLog(time.Now())
	c.followChangeLog(time.Now())
	if got := c.logApply.applier.position(); got.Sequence != fixture.last {
		t.Fatalf("the snapshot and what follows it must be applied: %+v", got)
	}
	if _, ok := heldDomain(t, c.logApply.applier, "one.test"); ok {
		t.Fatal("a domain the snapshot does not list is gone")
	}
	if _, ok := heldDomain(t, c.logApply.applier, "two.test"); !ok {
		t.Fatal("a domain the snapshot lists is held")
	}
}

func TestAnAgentThatOnlyFollowsTakesThePositionOfTheSnapshot(t *testing.T) {
	log := newTestLog(t)
	hubA, control := newFake("hub a"), newFake("control")
	publish(t, log, []*fakeSource{hubA, control}, 3)
	c := followerWith(t, log.public, hubA, control)
	c.followChangeLog(time.Now())
	// Two segments on, the first of them is gone and a snapshot stands for it.
	_, _, _ = log.next(t, 2)
	at := chainPosition{Sequence: log.last, Digest: log.digest}
	publish(t, log, []*fakeSource{hubA, control}, 1)
	hubA.list, control.list = hubA.list[len(hubA.list)-1:], control.list[len(control.list)-1:]
	signed := &logFixture{t: t, private: log.private, objects: map[string][]byte{}, state: map[string]snapshotHeld{}, last: at.Sequence, digest: at.Digest}
	signed.takeSnapshot(1)
	hubA.snapshot, control.snapshot = signed.snapshot, signed.snapshot

	// The first pass found no snapshot and left the route alone for a while.
	c.changeLog.snapshotRetryAt = time.Time{}
	c.followChangeLog(time.Now())
	if c.changeLog.position != at {
		t.Fatalf("expected the snapshot position, got %+v", c.changeLog.position)
	}
	c.followChangeLog(time.Now())
	if c.changeLog.position.Sequence != log.last {
		t.Fatalf("the segment after the snapshot must follow: %+v", c.changeLog.position)
	}
}

func TestAnInterruptedSwapKeepsTheAppliedLog(t *testing.T) {
	directory := filepath.Join(t.TempDir(), logStateDirectory)
	for _, path := range []string{directory + ".old", directory + ".next"} {
		if err := os.MkdirAll(path, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(directory+".old", "data.mdb"), []byte("kept"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := recoverLogState(directory); err != nil {
		t.Fatal(err)
	}
	if body, err := os.ReadFile(filepath.Join(directory, "data.mdb")); err != nil || string(body) != "kept" {
		t.Fatalf("the previous store must be back: %q %v", body, err)
	}
	for _, path := range []string{directory + ".old", directory + ".next"} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatalf("%s must be removed", path)
		}
	}
}
