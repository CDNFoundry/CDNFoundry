package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// fakeSource stands in for a hub or the control region.
type fakeSource struct {
	label    string
	down     atomic.Bool
	list     []segmentRange
	segments map[uint64][]byte
	calls    atomic.Int64
	// snapshot and objects stand for the full snapshot route and the objects it names.
	snapshot []byte
	objects  map[string][]byte
}

func (s *fakeSource) name() string { return s.label }

func (s *fakeSource) get(_ context.Context, path string, _ int64) (relayResponse, error) {
	s.calls.Add(1)
	if s.down.Load() {
		return relayResponse{}, errors.New("connection refused")
	}
	if path == snapshotPath {
		if s.snapshot == nil {
			return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
		}
		return relayResponse{Status: 200, Body: s.snapshot}, nil
	}
	if digest, found := strings.CutPrefix(path, "/edge/v1/change-log/objects/"); found {
		body, ok := s.objects[digest]
		if !ok {
			return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
		}
		return relayResponse{Status: 200, Body: body}, nil
	}
	if strings.HasPrefix(path, "/edge/v1/change-log/segments/") {
		first, _ := strconv.ParseUint(strings.TrimPrefix(path, "/edge/v1/change-log/segments/"), 10, 64)
		body, ok := s.segments[first]
		if !ok {
			return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
		}
		return relayResponse{Status: 200, Body: body}, nil
	}
	after, _ := strconv.ParseUint(strings.Split(strings.Split(path, "after=")[1], "&")[0], 10, 64)
	var pending []segmentRange
	for _, entry := range s.list {
		if entry.First > after {
			pending = append(pending, entry)
		}
	}
	if len(pending) == 0 {
		return relayResponse{Status: http.StatusNotModified}, nil
	}
	body, _ := json.Marshal(segmentList{Data: pending})
	return relayResponse{Status: 200, Body: body}, nil
}

func followerWith(t *testing.T, public string, sources ...relaySource) *client {
	t.Helper()
	c := testAgent(t, public)
	f := changeLogFollower{hubs: []hubEndpoint{{ID: "a"}, {ID: "b"}}, failures: map[string]sourceFailure{}, fixed: true}
	f.sources, f.control = sources[:len(sources)-1], sources[len(sources)-1]
	c.changeLog = f
	return c
}

func publish(t *testing.T, log *testLog, sources []*fakeSource, n int) {
	t.Helper()
	raw, descriptor, _ := log.next(t, n)
	for _, source := range sources {
		source.list = append(source.list, descriptor)
		source.segments[descriptor.First] = raw
	}
}

func newFake(label string) *fakeSource {
	return &fakeSource{label: label, segments: map[uint64][]byte{}}
}

func TestAgentReadsFromTheFirstHub(t *testing.T) {
	log := newTestLog(t)
	hubA, hubB, control := newFake("hub a"), newFake("hub b"), newFake("control")
	publish(t, log, []*fakeSource{hubA, hubB, control}, 3)
	c := followerWith(t, log.public, hubA, hubB, control)

	c.followChangeLog(time.Now())

	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 3 {
		t.Fatalf("expected verified sequence 3, got %d", sequence)
	}
	if hubB.calls.Load() != 0 || control.calls.Load() != 0 {
		t.Fatal("only the first hub should be asked while it answers")
	}
}

func TestFallbackGoesHubThenSecondHubThenControl(t *testing.T) {
	log := newTestLog(t)
	hubA, hubB, control := newFake("hub a"), newFake("hub b"), newFake("control")
	publish(t, log, []*fakeSource{hubA, hubB, control}, 2)
	c := followerWith(t, log.public, hubA, hubB, control)
	now := time.Now()

	hubA.down.Store(true)
	c.followChangeLog(now)
	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 2 || hubB.calls.Load() == 0 || control.calls.Load() != 0 {
		t.Fatalf("the second hub must serve when the first is down: sequence %d, hub b %d, control %d", sequence, hubB.calls.Load(), control.calls.Load())
	}

	publish(t, log, []*fakeSource{hubA, hubB, control}, 2)
	hubB.down.Store(true)
	c.followChangeLog(now.Add(time.Minute))
	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 4 {
		t.Fatalf("the control region must serve when both hubs are down, got %d", sequence)
	}
	if control.calls.Load() == 0 {
		t.Fatal("control was never asked")
	}
}

func TestADownHubIsSkippedDuringItsBackoffSoItOnlyAddsLatencyOnce(t *testing.T) {
	log := newTestLog(t)
	hubA, hubB, control := newFake("hub a"), newFake("hub b"), newFake("control")
	publish(t, log, []*fakeSource{hubA, hubB, control}, 1)
	c := followerWith(t, log.public, hubA, hubB, control)
	hubA.down.Store(true)
	hubB.down.Store(true)
	now := time.Now()

	c.followChangeLog(now)
	asked := hubA.calls.Load() + hubB.calls.Load()
	for i := 1; i <= 5; i++ {
		publish(t, log, []*fakeSource{hubA, hubB, control}, 1)
		c.followChangeLog(now.Add(time.Duration(i) * time.Second))
	}
	if hubA.calls.Load()+hubB.calls.Load() != asked {
		t.Fatal("hubs inside their backoff must not be asked again")
	}
	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 6 {
		t.Fatalf("delivery must continue through control, got %d", sequence)
	}
	hubA.down.Store(false)
	c.followChangeLog(now.Add(hubBackoffMaximum + time.Second))
	if hubA.calls.Load() == asked/2 {
		t.Fatal("a recovered hub must be tried again after its backoff")
	}
}

func TestATamperedSegmentFromAHubIsRefusedAndTheNextSourceServes(t *testing.T) {
	log := newTestLog(t)
	hubA, hubB, control := newFake("hub a"), newFake("hub b"), newFake("control")
	publish(t, log, []*fakeSource{hubA, hubB, control}, 2)
	hubA.segments[1] = []byte(strings.Replace(string(hubA.segments[1]), `"key":"k1"`, `"key":"evil"`, 1))
	c := followerWith(t, log.public, hubA, hubB, control)

	c.followChangeLog(time.Now())

	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 2 {
		t.Fatalf("the clean copy must be used, got %d", sequence)
	}
	if c.changeLog.refused != 1 {
		t.Fatalf("the tampered segment must be counted as refused, got %d", c.changeLog.refused)
	}
	if _, down := c.changeLog.failures["hub a"]; !down {
		t.Fatal("a source that sent a tampered segment must be set aside")
	}
}

func TestEverySourceTamperedLeavesThePositionUnchanged(t *testing.T) {
	log := newTestLog(t)
	hubA, hubB, control := newFake("hub a"), newFake("hub b"), newFake("control")
	publish(t, log, []*fakeSource{hubA, hubB, control}, 2)
	for _, source := range []*fakeSource{hubA, hubB, control} {
		source.segments[1] = []byte(strings.Replace(string(source.segments[1]), `"key":"k1"`, `"key":"evil"`, 1))
	}
	c := followerWith(t, log.public, hubA, hubB, control)

	c.followChangeLog(time.Now())

	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 0 {
		t.Fatalf("nothing unverified may be recorded, got %d", sequence)
	}
}

func TestAHubThatSkipsASegmentBreaksTheChainAndIsRefused(t *testing.T) {
	log := newTestLog(t)
	hubA, control := newFake("hub a"), newFake("control")
	publish(t, log, []*fakeSource{hubA, control}, 2)
	skipped, _, _ := log.next(t, 2) // published nowhere but the control region
	_ = skipped
	raw, descriptor, _ := log.next(t, 2)
	hubA.list, hubA.segments = []segmentRange{hubA.list[0], descriptor}, map[uint64][]byte{1: hubA.segments[1], descriptor.First: raw}
	c := followerWith(t, log.public, hubA, control)

	c.followChangeLog(time.Now())

	if sequence, _ := c.changeLogVerifiedSequence(); sequence != 2 {
		t.Fatalf("the verified prefix stays and the gap is not crossed, got %d", sequence)
	}
	if c.changeLog.refused == 0 {
		t.Fatal("the gap must be refused")
	}
}

func TestAgentReportsWhichSourceItReadsFromAndFallsBackToControl(t *testing.T) {
	log := newTestLog(t)
	hubA, hubB, control := newFake("hub a"), newFake("hub b"), newFake("control")
	publish(t, log, []*fakeSource{hubA, hubB, control}, 1)
	c := followerWith(t, log.public, hubA, hubB, control)
	now := time.Now()

	if _, known := c.changeLogSource(); known {
		t.Fatal("no source may be reported before a read has succeeded")
	}
	c.followChangeLog(now)
	if source, known := c.changeLogSource(); !known || source != "a" {
		t.Fatalf("the first hub's edge ID must be reported, got %q (known %v)", source, known)
	}

	publish(t, log, []*fakeSource{hubA, hubB, control}, 1)
	hubA.down.Store(true)
	c.followChangeLog(now.Add(time.Minute))
	if source, _ := c.changeLogSource(); source != "b" {
		t.Fatalf("the second hub must be reported when the first is down, got %q", source)
	}

	publish(t, log, []*fakeSource{hubA, hubB, control}, 1)
	hubB.down.Store(true)
	c.followChangeLog(now.Add(2 * time.Minute))
	if source, _ := c.changeLogSource(); source != "control" {
		t.Fatalf("control must be reported when every hub is down, got %q", source)
	}
}

func TestAnAgentWithoutHubsReportsNoSource(t *testing.T) {
	c := testAgent(t, newTestLog(t).public)
	if _, known := c.changeLogSource(); known {
		t.Fatal("an agent that does not follow the log has no source to report")
	}
}
