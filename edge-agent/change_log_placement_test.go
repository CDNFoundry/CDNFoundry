//go:build cgo

package main

import (
	"encoding/json"
	"reflect"
	"strconv"
	"strings"
	"testing"
	"time"
)

var rankingVectors = map[string][]string{
	"one.test":     {"cell-04", "cell-03", "cell-01", "cell-05", "cell-02"},
	"example.test": {"cell-01", "cell-05", "cell-03", "cell-04", "cell-02"},
	"only.test":    {"cell-03", "cell-02", "cell-04", "cell-05", "cell-01"},
	"moved.test":   {"cell-05", "cell-01", "cell-04", "cell-02", "cell-03"},
	"both.test":    {"cell-01", "cell-04", "cell-03", "cell-02", "cell-05"},
}

// The vector is computed by core/app/Support/ComputedPlacement.php; the two rankings must give the same order.
func TestTheRankingMatchesTheControlPlane(t *testing.T) {
	cells := []string{"cell-01", "cell-02", "cell-03", "cell-04", "cell-05"}
	for domain, want := range rankingVectors {
		if got := rankCells(domain, cells); !reflect.DeepEqual(got, want) {
			t.Fatalf("%s ranks %v, the control plane ranks %v", domain, got, want)
		}
	}
}

func TestPlacementPicksTheReplicasAndKeepsOtherCellsOut(t *testing.T) {
	cells := map[string][]string{"shared": {"cell-01", "cell-02", "cell-03", "cell-04"}, "quarantine": {"cell-05"}}
	replicas := func(pool string) (int, bool) { return 2, pool == "shared" }
	serving := edgeLocation{EdgeID: "host-a", Serving: true, Cells: cells}
	placement := placementObject{Domain: "one.test", Pools: []string{"shared"}, Overrides: map[string][]string{}}
	got := computeCells(placement, serving, replicas)
	if len(got) != 2 {
		t.Fatalf("two replicas expected: %v", got)
	}
	for _, cell := range got {
		if cell == "cell-05" {
			t.Fatalf("a cell of another pool must never serve the domain: %v", got)
		}
	}
	if again := computeCells(placement, serving, replicas); !reflect.DeepEqual(again, got) {
		t.Fatal("placement must be stable")
	}
	if none := computeCells(placement, edgeLocation{EdgeID: "host-a", Cells: cells}, replicas); len(none) != 0 {
		t.Fatalf("a host that does not serve gives no cells: %v", none)
	}
	placement.Overrides["host-a"] = []string{"cell-04", "cell-09"}
	if over := computeCells(placement, serving, replicas); !reflect.DeepEqual(over, []string{"cell-04"}) {
		t.Fatalf("an override replaces the computed cells and ignores cells the host lacks: %v", over)
	}
	placement.Overrides["host-a"] = []string{}
	if over := computeCells(placement, serving, replicas); len(over) != 0 {
		t.Fatalf("an empty override means the host serves nothing of the domain: %v", over)
	}
	moving := placementObject{Domain: "one.test", Pools: []string{"quarantine", "shared"}, Overrides: map[string][]string{}}
	if both := computeCells(moving, serving, replicas); len(both) != 3 || !strings.Contains(strings.Join(both, ","), "cell-05") {
		t.Fatalf("a domain moving between pools is served by both until it drains: %v", both)
	}
}

func TestTheCountryShowsOnlyWhenPublicHeadersShowIt(t *testing.T) {
	if publicCountry(edgeLocation{Country: "NL"}, false) != "" || publicCountry(edgeLocation{Country: ""}, true) != "" || publicCountry(edgeLocation{Country: "nl"}, true) != "" {
		t.Fatal("no country unless shown, set and well formed")
	}
	if publicCountry(edgeLocation{Country: "NL"}, true) != "NL" {
		t.Fatal("the country must show")
	}
}

func TestPlacementObjectsAreCheckedBeforeTheyAreHeld(t *testing.T) {
	good := `{"domain":"one.test","revision":3,"pools":["shared"],"overrides":{"host-a":["cell-01"]}}`
	if err := validateSharedObject(kindPlacement, "one.test", []byte(good)); err != nil {
		t.Fatal(err)
	}
	for name, body := range map[string]string{
		"another domain": `{"domain":"other.test","revision":3,"pools":["shared"],"overrides":{}}`,
		"bad pool":       `{"domain":"one.test","revision":3,"pools":["Bad Pool"],"overrides":{}}`,
		"bad cell":       `{"domain":"one.test","revision":3,"pools":["shared"],"overrides":{"host-a":["cell-99"]}}`,
		"no revision":    `{"domain":"one.test","pools":["shared"],"overrides":{}}`,
		"no overrides":   `{"domain":"one.test","revision":3,"pools":["shared"]}`,
	} {
		if validateSharedObject(kindPlacement, "one.test", []byte(body)) == nil {
			t.Fatalf("%s must be refused", name)
		}
	}
	if validateSharedObject(kindEdgeLocation, "host-a", []byte(`{"edge_id":"host-a","country_code":"NL","serving":true,"cells":{"shared":["cell-01"]}}`)) != nil {
		t.Fatal("a valid location must pass")
	}
	for _, body := range []string{`{"edge_id":"host-b","country_code":"NL","serving":true,"cells":{}}`, `{"edge_id":"host-a","country_code":"Netherlands","serving":true,"cells":{}}`, `{"edge_id":"host-a","country_code":"NL","cells":{}}`,
		`{"edge_id":"host-a","country_code":"NL","serving":true}`, `{"edge_id":"host-a","country_code":"NL","serving":true,"cells":{"shared":["cell-01"],"quarantine":["cell-01"]}}`} {
		if validateSharedObject(kindEdgeLocation, "host-a", []byte(body)) == nil {
			t.Fatalf("%s must be refused", body)
		}
	}
	if validateSharedObject(kindPool, "shared", []byte(`{"name":"shared","kind":"shared","replicas_per_edge":99}`)) == nil {
		t.Fatal("a pool cannot ask for more cells than a host has")
	}
}

func placedDefaults(show bool) map[string]any {
	defaults := platformDefaults("x-cdnf", false)
	defaults["public_headers"].(map[string]any)["show_pop_location"] = show
	return defaults
}

func placementChanges(d domainFixture, defaults map[string]any, revision uint64, overrides map[string][]string) []logChange {
	changes := d.split(defaults)
	for index, change := range changes {
		if change.Kind == kindPool {
			changes[index].Body = map[string]any{"name": "shared", "kind": "shared", "replicas_per_edge": 2}
		}
	}
	if overrides == nil {
		overrides = map[string][]string{}
	}
	return append(changes, logChange{Kind: kindPlacement, Key: d.Name, Body: map[string]any{"domain": d.Name, "revision": revision, "pools": []string{"shared"}, "overrides": overrides}})
}

func TestADomainWithoutAnArtifactIsServedFromTheLog(t *testing.T) {
	defaults := placedDefaults(true)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "only.test", ID: 9, Hostnames: []string{"www.only.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(append(placementChanges(d, defaults, 5, nil), hostLocation(true, "cell-01", "cell-02", "cell-03", "cell-04"))...)
	empty := state{Sequence: 1, Domains: map[string]json.RawMessage{}}
	c.followChangeLog(time.Now())
	// The placement is held, so the host serves the domain and fetches its record, with no artifact for it.
	c.effectiveState(empty)
	c.completeLogBodies()
	effective := c.effectiveState(empty)
	raw, ok := effective.Domains["log:only.test"]
	if !ok {
		t.Fatalf("the domain must be served from the log: %+v", c.logApply.report)
	}
	var built struct {
		Revision uint64   `json:"revision"`
		Cells    []string `json:"cells"`
		Settings struct {
			PublicHeaders struct {
				Pop string `json:"pop"`
			} `json:"public_headers"`
		} `json:"settings"`
	}
	if err := json.Unmarshal(raw, &built); err != nil {
		t.Fatal(err)
	}
	want := rankCells("only.test", []string{"cell-01", "cell-02", "cell-03", "cell-04"})[:2]
	if built.Revision != 5 || built.Settings.PublicHeaders.Pop != "NL" || len(built.Cells) != 2 || !reflect.DeepEqual(built.Cells, sortedCopy(want)) {
		t.Fatalf("revision, country and cells must come from the log: %+v want %v", built, want)
	}
	runtime, _, err := compileRuntime(effective, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(runtime["hosts"].(map[string]any)) != 1 {
		t.Fatalf("the log-only domain must reach the runtime: %v", runtime["hosts"])
	}
	status := c.logStatus()
	if status["log_only"] != 1 {
		t.Fatalf("the heartbeat must count log-only domains: %v", status)
	}
	// A tombstone for the domain and its placement removes it again.
	fixture.cut(logChange{Kind: kindPlacement, Key: d.Name}, logChange{Kind: kindDomain, Key: d.Name})
	c.followChangeLog(time.Now())
	if _, still := c.effectiveState(empty).Domains["log:only.test"]; still {
		t.Fatal("a removed domain must stop being served")
	}
}

func hostLocation(serving bool, cells ...string) logChange {
	return logChange{Kind: kindEdgeLocation, Key: "test", Body: map[string]any{"edge_id": "test", "country_code": "NL", "serving": serving, "cells": map[string]any{"shared": cells}}}
}

func sortedCopy(values []string) []string {
	out := append([]string{}, values...)
	for i := range out {
		for j := i + 1; j < len(out); j++ {
			if out[j] < out[i] {
				out[i], out[j] = out[j], out[i]
			}
		}
	}
	return out
}

func TestAHostThatDoesNotServeAndAnOverrideChangeWhatIsServed(t *testing.T) {
	defaults := placedDefaults(false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "moved.test", ID: 4, Hostnames: []string{"www.moved.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(append(placementChanges(d, defaults, 2, map[string][]string{"test": {"cell-02"}}), hostLocation(true, "cell-01", "cell-02"))...)
	empty := state{Sequence: 1, Domains: map[string]json.RawMessage{}}
	c.followChangeLog(time.Now())
	c.effectiveState(empty)
	c.completeLogBodies()
	effective := c.effectiveState(empty)
	var built struct {
		Cells    []string `json:"cells"`
		Settings struct {
			PublicHeaders struct {
				Pop string `json:"pop"`
			} `json:"public_headers"`
		} `json:"settings"`
	}
	if err := json.Unmarshal(effective.Domains["log:moved.test"], &built); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(built.Cells, []string{"cell-02"}) || built.Settings.PublicHeaders.Pop != "" {
		t.Fatalf("the override decides the cells, and the country stays hidden: %+v", built)
	}
	// The host stops serving: one location entry, no domain entry.
	fixture.cut(hostLocation(false, "cell-01", "cell-02"))
	c.followChangeLog(time.Now())
	if _, still := c.effectiveState(empty).Domains["log:moved.test"]; still {
		t.Fatal("a host that stops serving must drop the domains it only had from the log")
	}
}

func TestTheComputedCellsAreComparedWithTheArtifact(t *testing.T) {
	defaults := placedDefaults(true)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "both.test", ID: 3, Hostnames: []string{"www.both.test"}, Origin: "origin-a", Inherits: true, Revision: 4}
	fixture.cut(append(placementChanges(d, defaults, 4, nil), hostLocation(true, "cell-01", "cell-02", "cell-03"))...)
	cells := sortedCopy(rankCells("both.test", []string{"cell-01", "cell-02", "cell-03"})[:2])
	raw, _ := json.Marshal(d.snapshot(defaults, "NL", cells))
	s := state{Sequence: 4, Domains: map[string]json.RawMessage{"3": raw}}
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	c.effectiveState(s)
	if report := c.logApply.report; report.Equal != 1 || report.Differences != 0 || report.LogOnly != 0 {
		t.Fatalf("the host must compute the cells and country the control plane delivered: %+v", report)
	}
	// An artifact that disagrees with the computed placement is reported once it has had time to settle.
	wrong, _ := json.Marshal(d.snapshot(defaults, "NL", []string{"cell-01", "cell-02", "cell-03"}))
	s.Domains["3"] = wrong
	now := time.Now()
	c.logApply.now = func() time.Time { return now }
	c.effectiveState(s)
	now = now.Add(shadowGrace + time.Second)
	c.effectiveState(s)
	if c.logApply.report.Differences != 1 {
		t.Fatalf("a placement that differs from the artifact must be reported: %+v", c.logApply.report)
	}
}

// compare runs one comparison and records it as activated, as an activation does.
func compare(c *client, s state) state {
	effective := c.effectiveState(s)
	c.completeLogBodies()
	effective = c.effectiveState(s)
	c.afterActivation()
	return effective
}

func refusedKeys(c *client) []string {
	keys := []string{}
	list, _ := c.logStatus()["refused"].([]map[string]any)
	for _, entry := range list {
		keys = append(keys, entry["kind"].(string)+" "+entry["key"].(string))
	}
	return keys
}

func TestARefusedEntryStaysListedUntilALaterEntryApplies(t *testing.T) {
	defaults := placedDefaults(false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(append(placementChanges(d, defaults, 1, nil), hostLocation(true, "cell-01"))...)
	empty := state{Sequence: 1, Domains: map[string]json.RawMessage{}}
	c.followChangeLog(time.Now())
	compare(c, empty)
	if keys := refusedKeys(c); len(keys) != 0 || c.logServedSequence() != fixture.last {
		t.Fatalf("a host that serves the whole log refuses nothing: %v at %d", keys, c.logServedSequence())
	}
	fixture.cut(logChange{Kind: kindPlacement, Key: "one.test", Body: map[string]any{"domain": "one.test", "revision": 2, "pools": []string{"Bad Pool"}, "overrides": map[string][]string{}}})
	c.followChangeLog(time.Now())
	compare(c, empty)
	if keys := refusedKeys(c); !reflect.DeepEqual(keys, []string{"placement one.test"}) {
		t.Fatalf("the refusal must be listed: %v", keys)
	}
	// A restarted agent has the same applied log and must still know what it refused.
	restarted := &client{dir: c.dir, id: c.id, changeLog: c.changeLog, logApply: newLogApplyState(c.logApply.applier)}
	compare(restarted, empty)
	if keys := refusedKeys(restarted); !reflect.DeepEqual(keys, []string{"placement one.test"}) || restarted.logServedSequence() != fixture.last {
		t.Fatalf("a restart must not forget a refusal: %v", keys)
	}
	fixture.cut(logChange{Kind: kindPlacement, Key: "one.test", Body: map[string]any{"domain": "one.test", "revision": 3, "pools": []string{"shared"}, "overrides": map[string][]string{}}})
	c.followChangeLog(time.Now())
	if keys := refusedKeys(c); len(keys) != 1 {
		t.Fatalf("the refusal belongs to what is served until the next activation: %v", keys)
	}
	compare(c, empty)
	if keys := refusedKeys(c); len(keys) != 0 {
		t.Fatalf("a later valid entry clears the refusal: %v", keys)
	}
}

func TestTheNewerRevisionDecidesAndAnOlderArtifactIsNotClaimed(t *testing.T) {
	defaults := placedDefaults(false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-new", Inherits: true}
	fixture.cut(append(placementChanges(d, defaults, 5, map[string][]string{"test": {"cell-01"}}), hostLocation(true, "cell-01"))...)
	old := d
	old.Origin = "origin-old"
	s := artifactState(t, defaults, 4, old)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	// The first comparison after a start has no history: the revision, not the order of arrival, decides.
	if effective := compare(c, s); !strings.Contains(string(effective.Domains["1"]), "origin-new") {
		t.Fatalf("the log carries revision 5 and the artifact revision 4: %+v", c.logApply.report)
	}
	if keys := refusedKeys(c); len(keys) != 0 {
		t.Fatalf("revision 5 is served from the log: %v", keys)
	}
	// An artifact of a later revision wins over a log that has not caught up, even when a log entry arrives after it.
	newest := d
	newest.Origin = "origin-newest"
	s = artifactState(t, defaults, 6, newest)
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: placedDefaults(false)}, hostLocation(true, "cell-01", "cell-02"))
	c.followChangeLog(time.Now())
	compare(c, s)
	if effective := compare(c, s); !strings.Contains(string(effective.Domains["1"]), "origin-newest") {
		t.Fatalf("revision 6 must not be replaced by revision 5: %+v", c.logApply.report)
	}
	// The log record of revision 7 cannot be fetched: the artifact keeps serving and the host does not claim revision 7.
	d.Origin = "origin-seven"
	segment := fixture.cut(placementChanges(d, defaults, 7, map[string][]string{"test": {"cell-01"}})...)
	c.logApply.assigned = map[string]bool{}
	if _, err := c.logApply.applier.applySegment(fixture.verified(segment), func(string) bool { return false }, fixture.fetch); err != nil {
		t.Fatal(err)
	}
	c.logApply.placementsChanged["one.test"] = true
	if effective := c.effectiveState(s); !strings.Contains(string(effective.Domains["1"]), "origin-newest") {
		t.Fatal("a domain whose record is not held keeps its artifact")
	}
	c.afterActivation()
	if keys := refusedKeys(c); !reflect.DeepEqual(keys, []string{"domain one.test"}) {
		t.Fatalf("the host must say it does not serve the revision: %v", keys)
	}
}

func TestADomainWithoutAPlacementEntryIsNotClaimed(t *testing.T) {
	defaults := placedDefaults(false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(d.split(defaults)...)
	s := artifactState(t, defaults, 1, d)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	compare(c, s)
	if c.logServedSequence() != 0 {
		t.Fatal("a host whose location is not in the log claims no sequence")
	}
	fixture.cut(hostLocation(true, "cell-01"))
	c.followChangeLog(time.Now())
	compare(c, s)
	if keys := refusedKeys(c); c.logServedSequence() != fixture.last || !reflect.DeepEqual(keys, []string{"domain one.test"}) {
		t.Fatalf("a domain with no placement entry must be withheld: %v at %d", keys, c.logServedSequence())
	}
}

func TestTheLocationOfAnotherHostIsNotFetched(t *testing.T) {
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	fixture.cut(logChange{Kind: kindEdgeLocation, Key: "another", Body: map[string]any{"edge_id": "another", "country_code": "NL", "serving": true, "cells": map[string]any{}}})
	generation := c.logApply.applier.sharedGeneration
	c.followChangeLog(time.Now())
	if c.logApply.lastApply.Fetched != 0 || c.logApply.applier.sharedGeneration != generation {
		t.Fatalf("another host's location must cost nothing here: %+v", c.logApply.lastApply)
	}
}

func TestMoreRefusalsThanAreKeptStayFlagged(t *testing.T) {
	held := refusals{Entries: map[string]rejectedEntry{}}
	var rejected []rejectedEntry
	for index := 0; index <= maximumRefusedKept; index++ {
		rejected = append(rejected, rejectedEntry{Sequence: uint64(index + 1), Kind: "future", Key: strconv.Itoa(index)})
	}
	held = held.after(verifiedSegment{}, rejected)
	if len(held.Entries) != maximumRefusedKept || !held.More {
		t.Fatalf("the kept refusals are bounded: %d %v", len(held.Entries), held.More)
	}
	if held = held.after(verifiedSegment{}, nil); !held.More {
		t.Fatal("a refusal that was not kept can never be cleared by name")
	}
}

func TestTheServedSequenceIsTheOneTheLastActivationUsed(t *testing.T) {
	defaults := placedDefaults(false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(append(placementChanges(d, defaults, 1, nil), hostLocation(true, "cell-01"))...)
	c.followChangeLog(time.Now())
	empty := state{Sequence: 1, Domains: map[string]json.RawMessage{}}
	if c.logServedSequence() != 0 {
		t.Fatal("nothing is served before an activation")
	}
	c.effectiveState(empty)
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-later", false)})
	c.followChangeLog(time.Now())
	c.afterActivation()
	if got := c.logServedSequence(); got != fixture.last-1 {
		t.Fatalf("the activation was built before the last segment applied: served %d, applied %d", got, fixture.last)
	}
}
