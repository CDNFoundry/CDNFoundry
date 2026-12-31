//go:build cgo

package main

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// logFixture builds a signed change log the way the control plane does: a domain snapshot is split into a domain
// record and the shared objects it names (AppendDomainChangeLogEntries), then cut into signed segments.
type logFixture struct {
	t        *testing.T
	public   string
	private  ed25519.PrivateKey
	last     uint64
	digest   string
	mu       sync.Mutex
	objects  map[string][]byte
	segments map[uint64][]byte
	list     []segmentRange
	down     bool
	fetches  int
	tamper   func(digest string, body []byte) []byte
	// state is the live object of every kind and key, from which a full snapshot is built.
	state    map[string]snapshotHeld
	snapshot []byte
}

type snapshotHeld struct {
	sequence          uint64
	kind, key, digest string
}

func newLogFixture(t *testing.T) *logFixture {
	t.Helper()
	public, private, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	return &logFixture{t: t, public: hex.EncodeToString(public), private: private, objects: map[string][]byte{}, segments: map[uint64][]byte{}}
}

func (f *logFixture) name() string { return "fixture" }

func (f *logFixture) get(_ context.Context, path string, _ int64) (relayResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.down {
		return relayResponse{}, errors.New("connection refused")
	}
	switch {
	case path == snapshotPath:
		if f.snapshot == nil {
			return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
		}
		return relayResponse{Status: 200, Body: f.snapshot}, nil
	case strings.HasPrefix(path, "/edge/v1/change-log/objects/"):
		f.fetches++
		digest := strings.TrimPrefix(path, "/edge/v1/change-log/objects/")
		body, ok := f.objects[digest]
		if !ok {
			return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
		}
		if f.tamper != nil {
			body = f.tamper(digest, body)
		}
		return relayResponse{Status: 200, Body: body}, nil
	case strings.HasPrefix(path, "/edge/v1/change-log/segments/"):
		first, _ := strconv.ParseUint(strings.TrimPrefix(path, "/edge/v1/change-log/segments/"), 10, 64)
		body, ok := f.segments[first]
		if !ok {
			return relayResponse{}, &httpStatusError{Status: "404", Code: 404}
		}
		return relayResponse{Status: 200, Body: body}, nil
	}
	after, _ := strconv.ParseUint(strings.Split(strings.Split(path, "after=")[1], "&")[0], 10, 64)
	var pending []segmentRange
	for _, entry := range f.list {
		if entry.First > after {
			pending = append(pending, entry)
		}
	}
	if len(pending) == 0 {
		return relayResponse{Status: http.StatusNotModified}, nil
	}
	list := segmentList{Data: pending}
	list.Head = &struct {
		LastSequence uint64 `json:"last_sequence"`
		Digest       string `json:"digest"`
	}{f.last, f.digest}
	body, _ := json.Marshal(list)
	return relayResponse{Status: 200, Body: body}, nil
}

type logChange struct {
	Kind, Key string
	Body      any // nil is a tombstone
}

// cut signs one segment holding the changes, in order, and publishes it.
func (f *logFixture) cut(changes ...logChange) []byte {
	f.mu.Lock()
	defer f.mu.Unlock()
	first := f.last + 1
	var entries []string
	for index, change := range changes {
		sequence := first + uint64(index)
		if f.state == nil {
			f.state = map[string]snapshotHeld{}
		}
		delete(f.state, objectID(change.Kind, change.Key))
		if change.Body == nil {
			entries = append(entries, fmt.Sprintf(`{"digest":null,"key":%q,"kind":%q,"previous_digest":null,"sequence":%d,"tombstone":true}`, change.Key, change.Kind, sequence))
			continue
		}
		body, err := json.Marshal(change.Body)
		if err != nil {
			f.t.Fatal(err)
		}
		sum := sha256.Sum256(body)
		digest := hex.EncodeToString(sum[:])
		f.objects[digest] = body
		f.state[objectID(change.Kind, change.Key)] = snapshotHeld{sequence, change.Kind, change.Key, digest}
		entries = append(entries, fmt.Sprintf(`{"digest":%q,"key":%q,"kind":%q,"previous_digest":null,"sequence":%d,"tombstone":false}`, digest, change.Key, change.Kind, sequence))
	}
	last := first + uint64(len(changes)) - 1
	previous := "null"
	if f.digest != "" {
		previous = `"` + f.digest + `"`
	}
	document := fmt.Sprintf(`{"entries":[%s],"first_sequence":%d,"last_sequence":%d,"previous_digest":%s,"version":1}`, strings.Join(entries, ","), first, last, previous)
	sum := sha256.Sum256([]byte(document))
	digest := hex.EncodeToString(sum[:])
	signature := hex.EncodeToString(ed25519.Sign(f.private, segmentMessage(digest, first, last, f.digest)))
	raw := []byte(fmt.Sprintf(`{"digest":%q,"signature":%q,"document":%s}`, digest, signature, document))
	f.segments[first] = raw
	f.list = append(f.list, segmentRange{First: first, Last: last, Digest: digest, Previous: f.digest})
	f.last, f.digest = last, digest
	return raw
}

func (f *logFixture) verified(raw []byte) verifiedSegment {
	f.t.Helper()
	c := &client{dir: f.t.TempDir(), id: identity{EdgeID: "test", PublicKey: f.public}}
	segment, err := c.verifySegmentSigned(raw)
	if err != nil {
		f.t.Fatal(err)
	}
	return segment
}

// domainFixture is the snapshot the control plane compiles for one domain, before it is split. The artifact
// of an edge is the same snapshot with that edge's cells and public header country.
type domainFixture struct {
	Name         string
	ID           int
	Revision     int
	Hostnames    []string
	Origin       string
	Certificate  string
	Rules        []any
	Inherits     bool
	Diagnostics  string
	Language     string
	CacheProfile string
}

func (d domainFixture) certificateObject() map[string]any {
	return map[string]any{"id": d.Certificate, "certificate_pem": "-----BEGIN CERTIFICATE-----\n" + d.Certificate + "\n-----END CERTIFICATE-----", "chain_pem": "", "expires_at": 4102444800, "names": []any{d.Hostnames[0]}}
}

func platformDefaults(prefix string, diagnostics bool) map[string]any {
	return map[string]any{
		"proxy_defaults": map[string]any{"enabled": true, "diagnostics": "inherit", "diagnostic_response_headers": diagnostics, "connect_timeout_ms": 1000},
		"public_headers": map[string]any{"enabled": true, "prefix": prefix},
	}
}

var (
	fixtureCacheProfile       = map[string]any{"name": "standard", "profile": map[string]any{"max_object_bytes": 1048576, "areas": 4}}
	fixtureCompressionProfile = map[string]any{"name": "standard", "profile": map[string]any{"gzip": true, "brotli": true}}
	fixtureWAFProfile         = map[string]any{"name": "standard", "mode": "detect", "paranoia_level": 1, "inbound_threshold": 5}
)

// snapshot builds the artifact form of the domain as the control plane compiles it (ReconcileEdgeDomain).
func (d domainFixture) snapshot(defaults map[string]any, pop string, cells []string) map[string]any {
	headers := defaults["public_headers"].(map[string]any)
	proxy := defaults["proxy_defaults"].(map[string]any)
	choice := d.Diagnostics
	if choice == "" {
		choice = "inherit"
	}
	diagnostics := headers["enabled"].(bool) && (choice == "enabled" || (choice == "inherit" && proxy["diagnostic_response_headers"].(bool)))
	settings := map[string]any{}
	if d.Inherits {
		maps.Copy(settings, proxy)
		settings["maintenance"] = nil
	} else {
		settings["connect_timeout_ms"], settings["maintenance"] = 2500, nil
	}
	settings["enabled"], settings["diagnostics"], settings["diagnostic_headers"] = true, choice, diagnostics
	if d.Language != "" {
		settings["page_language"] = d.Language
	}
	if platform, _ := proxy["localized_error_pages"].(bool); d.Language == "country" || (d.Language == "" && platform) {
		settings["localized_pages"] = true
	}
	settings["public_headers"] = map[string]any{"enabled": headers["enabled"], "prefix": headers["prefix"], "pop": pop, "diagnostics": diagnostics}
	hostnames := []any{}
	for _, name := range d.Hostnames {
		host := map[string]any{"hostname": name, "type": "A", "ttl": 60, "tls_certificate_id": nil,
			"origin": map[string]any{"host": d.Origin, "port": 80, "scheme": "http", "host_header": name, "verify_tls": false}}
		if d.Certificate != "" {
			host["tls_certificate_id"] = d.Certificate
		}
		hostnames = append(hostnames, host)
	}
	tls := map[string]any{"mode": "disabled", "certificate": nil, "certificates": []any{}}
	if d.Certificate != "" {
		tls = map[string]any{"mode": "custom", "certificate": d.certificateObject(), "certificates": []any{d.certificateObject()}}
	}
	cacheProfile := d.CacheProfile
	if cacheProfile == "" {
		cacheProfile = "standard"
	}
	rules := map[string]any{}
	if len(d.Rules) > 0 {
		rules["redirects"] = d.Rules
	}
	return map[string]any{
		"schema_version": 1, "domain_id": d.ID, "domain": d.Name, "revision": d.Revision, "settings": settings,
		"cache":       map[string]any{"enabled": true, "edge_ttl_seconds": 60, "epoch": 1, "development_mode_until": nil, "profile_name": cacheProfile, "profile": fixtureCacheProfile["profile"]},
		"compression": map[string]any{"profile_name": "standard", "gzip": true, "brotli": true},
		"security":    map[string]any{"profile": "standard", "limits": map[string]any{"requests_per_second": 100}, "rules": []any{}},
		"waf":         map[string]any{"name": "standard", "mode": "detect", "paranoia_level": 1, "inbound_threshold": 5, "tuning": map[string]any{}, "ruleset": "ruleset-1", "exclusions": []any{}},
		"rules":       rules, "tls": tls, "pools": []any{"shared"}, "hostnames": hostnames, "cells": cells,
	}
}

// split turns a snapshot into the objects the control plane appends for it, mirroring AppendDomainChangeLogEntries.
func (d domainFixture) split(defaults map[string]any) []logChange {
	snapshot := d.snapshot(defaults, "", nil)
	changes := []logChange{
		{kindPlatformDefaults, "proxy", defaults}, {kindPool, "shared", map[string]any{"name": "shared", "kind": "shared"}},
		{kindCacheProfile, "standard", fixtureCacheProfile}, {kindCompressionProfile, "standard", fixtureCompressionProfile},
		{kindWAFProfile, "standard", fixtureWAFProfile}, {kindWAFRuleset, "managed", map[string]any{"ruleset": "ruleset-1"}},
	}
	references := map[string]any{kindPlatformDefaults: "proxy", kindPool: "shared", kindCacheProfile: "standard", kindCompressionProfile: "standard", kindWAFProfile: "standard", kindWAFRuleset: "managed"}
	record := map[string]any{}
	for key, value := range snapshot {
		record[key] = value
	}
	delete(record, "revision")
	delete(record, "cells")
	settings := map[string]any{"enabled": true, "diagnostics": snapshot["settings"].(map[string]any)["diagnostics"], "inherits_defaults": true}
	if !d.Inherits {
		own := map[string]any{}
		maps.Copy(own, snapshot["settings"].(map[string]any))
		delete(own, "public_headers")
		delete(own, "diagnostic_headers")
		settings = own
	}
	record["settings"] = settings
	cache := map[string]any{}
	maps.Copy(cache, snapshot["cache"].(map[string]any))
	delete(cache, "profile")
	delete(cache, "profile_name")
	record["cache"] = cache
	compression := map[string]any{"gzip": true, "brotli": true}
	record["compression"] = compression
	// Only what differs from the profile stays in the record, and never the rule set (the PHP array_filter).
	waf := map[string]any{}
	for name, value := range snapshot["waf"].(map[string]any) {
		if profileValue, inProfile := fixtureWAFProfile[name]; name == "ruleset" || (inProfile && name != "name" && reflect.DeepEqual(profileValue, value)) {
			continue
		}
		waf[name] = value
	}
	record["waf"] = waf
	tls := snapshot["tls"].(map[string]any)
	reference := map[string]any{"mode": tls["mode"], "certificate": nil, "certificates": []any{}}
	if d.Certificate != "" {
		changes = append(changes, logChange{kindCertificate, d.Certificate, d.certificateObject()})
		reference["certificate"], reference["certificates"] = d.Certificate, []any{d.Certificate}
	}
	record["tls"] = reference
	record["references"] = references
	return append(changes, logChange{kindDomain, d.Name, record})
}

func applierFor(t *testing.T) *logApplier {
	t.Helper()
	applier, err := openLogApplier(t.TempDir(), "test")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(applier.close)
	return applier
}

func (f *logFixture) fetch(digest string) ([]byte, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.fetches++
	body, ok := f.objects[digest]
	if !ok {
		return nil, errors.New("not found")
	}
	if f.tamper != nil {
		body = f.tamper(digest, body)
	}
	return body, nil
}

func everyone(string) bool { return true }

func heldDomain(t *testing.T, applier *logApplier, name string) (string, bool) {
	t.Helper()
	view, done, err := applier.view()
	if err != nil {
		t.Fatal(err)
	}
	defer done()
	_, body, ok := view.resolve(kindDomain, name)
	return string(body), ok
}

func TestRehydratedRecordCompilesToTheArtifactRecords(t *testing.T) {
	for _, d := range []domainFixture{
		{Name: "plain.test", ID: 1, Hostnames: []string{"www.plain.test"}, Origin: "origin-a", Inherits: true},
		{Name: "own.test", ID: 2, Hostnames: []string{"www.own.test", "api.own.test"}, Origin: "2001:db8::10", Certificate: "cert-own",
			Rules: []any{map[string]any{"conditions": []any{map[string]any{"field": "path", "operator": "starts_with", "value": "/old"}}, "action": map[string]any{"status_code": 301, "target": "https"}}}},
		{Name: "shown.test", ID: 3, Hostnames: []string{"www.shown.test"}, Origin: "origin-b", Inherits: true, Diagnostics: "enabled"},
		{Name: "country.test", ID: 4, Hostnames: []string{"www.country.test"}, Origin: "origin-b", Language: "country"},
		{Name: "english.test", ID: 5, Hostnames: []string{"www.english.test"}, Origin: "origin-b", Language: "english"},
	} {
		for _, localized := range []bool{false, true} {
			defaults := platformDefaults("x-cdnf", false)
			defaults["proxy_defaults"].(map[string]any)["localized_error_pages"] = localized
			fixture := newLogFixture(t)
			applier := applierFor(t)
			segment := fixture.verified(fixture.cut(d.split(defaults)...))
			if _, err := applier.applySegment(segment, everyone, fixture.fetch); err != nil {
				t.Fatalf("%s: %v", d.Name, err)
			}
			artifact, _ := json.Marshal(d.snapshot(defaults, "DE", []string{"cell-01", "cell-02"}))
			view, done, _ := applier.view()
			_, record, _ := view.resolve(kindDomain, d.Name)
			placement, _ := placementOf(artifact)
			rebuilt, _, err := rehydrateDomain(record, view, placement)
			done()
			if err != nil {
				t.Fatalf("%s: %v", d.Name, err)
			}
			encoded, _ := json.Marshal(rebuilt)
			if !canonicalEqual(artifact, encoded) {
				t.Fatalf("%s: the rehydrated snapshot differs from the artifact at %s", d.Name, firstDifferenceOf(artifact, encoded))
			}
			if equal, difference := sameRecords(artifact, encoded); !equal {
				t.Fatalf("%s: host records differ: %s", d.Name, difference)
			}
		}
	}
}

func firstDifferenceOf(left, right []byte) string {
	var a, b any
	_ = json.Unmarshal(left, &a)
	_ = json.Unmarshal(right, &b)
	return firstDifference("", a, b)
}

func TestSegmentIsAppliedWholeAndTombstonesRemoveRecords(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	applier := applierFor(t)
	first := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	second := domainFixture{Name: "two.test", ID: 2, Hostnames: []string{"www.two.test"}, Origin: "origin-b", Certificate: "cert-two"}
	changes := append(first.split(defaults), second.split(defaults)...)
	result, err := applier.applySegment(fixture.verified(fixture.cut(changes...)), everyone, fixture.fetch)
	if err != nil {
		t.Fatal(err)
	}
	if result.Entries != len(changes) || applier.position().Sequence != uint64(len(changes)) {
		t.Fatalf("expected %d entries applied, got %+v at %+v", len(changes), result, applier.position())
	}
	for _, name := range []string{"one.test", "two.test"} {
		if _, ok := heldDomain(t, applier, name); !ok {
			t.Fatalf("%s is not held", name)
		}
	}
	if _, err := applier.applySegment(fixture.verified(fixture.cut(logChange{Kind: kindDomain, Key: "one.test"})), everyone, fixture.fetch); err != nil {
		t.Fatal(err)
	}
	if _, ok := heldDomain(t, applier, "one.test"); ok {
		t.Fatal("a tombstone must remove the domain")
	}
	if _, ok := heldDomain(t, applier, "two.test"); !ok {
		t.Fatal("a tombstone must remove only its own domain")
	}
}

func TestReapplyingASegmentChangesNothing(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	applier := applierFor(t)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	segment := fixture.verified(fixture.cut(d.split(defaults)...))
	if _, err := applier.applySegment(segment, everyone, fixture.fetch); err != nil {
		t.Fatal(err)
	}
	before := applier.position()
	fetches := fixture.fetches
	result, err := applier.applySegment(segment, everyone, fixture.fetch)
	if err != nil || !result.AlreadyApplied || applier.position() != before || fixture.fetches != fetches {
		t.Fatalf("a replay must be a no-op: %+v %v", result, err)
	}
}

func TestSegmentsMustFollowTheAppliedPosition(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	applier := applierFor(t)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	first := fixture.verified(fixture.cut(d.split(defaults)...))
	second := fixture.verified(fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-new", false)}))
	third := fixture.verified(fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-newer", false)}))
	if _, err := applier.applySegment(second, everyone, fixture.fetch); !isLogRejection(err) {
		t.Fatalf("a segment that skips its predecessor must be refused, got %v", err)
	}
	if applier.position().Sequence != 0 {
		t.Fatal("a refused segment must not move the position")
	}
	if _, err := applier.applySegment(first, everyone, fixture.fetch); err != nil {
		t.Fatal(err)
	}
	if _, err := applier.applySegment(third, everyone, fixture.fetch); !isLogRejection(err) {
		t.Fatalf("a gap must be refused, got %v", err)
	}
	if _, err := applier.applySegment(second, everyone, fixture.fetch); err != nil {
		t.Fatal(err)
	}
	if _, err := applier.applySegment(third, everyone, fixture.fetch); err != nil {
		t.Fatal(err)
	}
}

func TestAnInvalidEntryKeepsItsPreviousRecordAndTheRestOfTheSegmentApplies(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	applier := applierFor(t)
	good := domainFixture{Name: "good.test", ID: 1, Hostnames: []string{"www.good.test"}, Origin: "origin-a", Inherits: true}
	if _, err := applier.applySegment(fixture.verified(fixture.cut(good.split(defaults)...)), everyone, fixture.fetch); err != nil {
		t.Fatal(err)
	}
	goodBefore, _ := heldDomain(t, applier, "good.test")
	// One segment: a valid change to one domain, a domain whose origin has no host, and a good domain's record
	// turned invalid.
	other := domainFixture{Name: "other.test", ID: 3, Hostnames: []string{"www.other.test"}, Origin: "origin-b", Inherits: true}
	bad := domainFixture{Name: "bad.test", ID: 2, Hostnames: []string{"www.bad.test"}, Origin: "origin-a", Inherits: true}
	record := bad.split(defaults)[6]
	record.Body.(map[string]any)["hostnames"] = []any{map[string]any{"hostname": "www.bad.test", "type": "A", "ttl": 60, "tls_certificate_id": nil, "origin": map[string]any{"port": 80}}}
	broken := good.split(defaults)[6]
	broken.Body.(map[string]any)["hostnames"] = []any{map[string]any{"hostname": "www.good.test", "origin": map[string]any{}}}
	segment := fixture.verified(fixture.cut(other.split(defaults)[6], record, broken))
	result, err := applier.applySegment(segment, everyone, fixture.fetch)
	if err != nil {
		t.Fatalf("an invalid entry must not stop the log: %v", err)
	}
	if len(result.Rejected) != 2 || result.Rejected[0].Kind != kindDomain {
		t.Fatalf("both invalid entries must be reported: %+v", result.Rejected)
	}
	if after, _ := heldDomain(t, applier, "good.test"); after != goodBefore {
		t.Fatal("a rejected update must leave the previous record in place")
	}
	if _, ok := heldDomain(t, applier, "bad.test"); ok {
		t.Fatal("a rejected new domain must not be held")
	}
	if _, ok := heldDomain(t, applier, "other.test"); !ok {
		t.Fatal("the valid entry of the same segment must be applied")
	}
	if applier.position().Sequence != 10 {
		t.Fatalf("the applied position must move past the segment: %+v", applier.position())
	}
}

func TestAnObjectThatDoesNotMatchItsDigestIsNotApplied(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	applier := applierFor(t)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	segment := fixture.verified(fixture.cut(d.split(defaults)...))
	fixture.tamper = func(_ string, body []byte) []byte {
		return append([]byte(nil), []byte(strings.Replace(string(body), "origin-a", "origin-z", 1))...)
	}
	_, err := applier.applySegment(segment, everyone, fixture.fetch)
	if err == nil || isLogRejection(err) {
		t.Fatalf("a tampered object is a source failure, not a rejection: %v", err)
	}
	if applier.position().Sequence != 0 {
		t.Fatal("nothing may be applied")
	}
	fixture.tamper = nil
	if _, err := applier.applySegment(segment, everyone, fixture.fetch); err != nil {
		t.Fatalf("the same segment applies once the source is honest: %v", err)
	}
}

func TestAWriteFailureKeepsThePreviousState(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	applier := applierFor(t)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	segment := fixture.verified(fixture.cut(d.split(defaults)...))
	logApplyFault = func(stage string) error { return errors.New("injected " + stage) }
	_, err := applier.applySegment(segment, everyone, fixture.fetch)
	logApplyFault = nil
	if err == nil || applier.position().Sequence != 0 {
		t.Fatalf("an aborted transaction must leave the environment empty: %v", err)
	}
	if _, ok := heldDomain(t, applier, "one.test"); ok {
		t.Fatal("no record may survive an aborted transaction")
	}
}

// agentWithLog builds an agent that follows the fixture as its only source and applies what it verifies.
func agentWithLog(t *testing.T, fixture *logFixture) *client {
	t.Helper()
	c := &client{dir: t.TempDir(), id: identity{EdgeID: "test", PublicKey: fixture.public}}
	c.changeLog = changeLogFollower{hubs: []hubEndpoint{{ID: "a"}}, failures: map[string]sourceFailure{}, fixed: true}
	c.changeLog.sources, c.changeLog.control = []relaySource{fixture}, fixture
	applier := applierFor(t)
	c.logApply = newLogApplyState(applier)
	return c
}

func artifactState(t *testing.T, defaults map[string]any, revision int, domains ...domainFixture) state {
	t.Helper()
	s := state{Sequence: uint64(revision), Domains: map[string]json.RawMessage{}}
	for _, d := range domains {
		d.Revision = revision
		raw, err := json.Marshal(d.snapshot(defaults, "", []string{"cell-01"}))
		if err != nil {
			t.Fatal(err)
		}
		s.Domains[strconv.Itoa(d.ID)] = raw
	}
	return s
}

func TestAPlatformDefaultChangeReachesEveryHostWithoutADomainChange(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	var domains []domainFixture
	var changes []logChange
	for index := 0; index < 40; index++ {
		d := domainFixture{Name: fmt.Sprintf("d%d.test", index), ID: index + 1, Hostnames: []string{fmt.Sprintf("www.d%d.test", index), fmt.Sprintf("api.d%d.test", index)}, Origin: "origin-a", Inherits: index%2 == 0}
		if index%5 == 0 {
			d.Certificate = fmt.Sprintf("cert-%d", index)
		}
		domains = append(domains, d)
		changes = append(changes, d.split(defaults)...)
	}
	fixture.cut(changes...)
	s := artifactState(t, defaults, 7, domains...)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	if c.logApply.applier.position().Sequence != uint64(len(changes)) {
		t.Fatalf("the log was not applied: %+v", c.logApply.applier.position())
	}
	c.effectiveState(s)
	if report := c.logApply.report; report.Equal != 40 || report.Differences != 0 {
		t.Fatalf("the log and the artifacts must agree before the change: %+v", report)
	}
	// One entry changes the platform defaults. No domain record changes, and no artifact is delivered.
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-changed", true)})
	c.followChangeLog(time.Now())
	effective := c.effectiveState(s)
	runtime, _, err := compileRuntime(effective, nil)
	if err != nil {
		t.Fatal(err)
	}
	hosts := runtime["hosts"].(map[string]any)
	if len(hosts) != 80 {
		t.Fatalf("expected 80 hostnames, got %d", len(hosts))
	}
	for name, record := range hosts {
		headers := record.(map[string]any)["settings"].(map[string]any)["public_headers"].(map[string]any)
		if headers["prefix"] != "x-changed" {
			t.Fatalf("%s still serves the old platform default: %v", name, headers)
		}
	}
	if report := c.logApply.report; report.LogAhead != 40 {
		t.Fatalf("every domain must follow the log: %+v", report)
	}
	// The untouched artifacts are not rewritten: the change was one entry.
	if got := c.logApply.lastApply.Entries; got != 1 {
		t.Fatalf("the platform change must be one entry, got %d", got)
	}
}

func TestAnArtifactThatIsAheadOfTheLogIsNotRolledBack(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(d.split(defaults)...)
	s := artifactState(t, defaults, 1, d)
	c.followChangeLog(time.Now())
	c.noteAssignments(s)
	c.completeLogBodies()
	c.effectiveState(s)
	// The artifact moves first: the origin changed, and the log has not published it yet.
	moved := d
	moved.Origin = "origin-new"
	ahead := artifactState(t, defaults, 2, moved)
	for range 3 {
		effective := c.effectiveState(ahead)
		if string(effective.Domains["1"]) != string(ahead.Domains["1"]) {
			t.Fatal("the artifact is newer and must keep serving until the log catches up")
		}
	}
	if report := c.logApply.report; report.ArtifactAhead != 1 || report.Differences != 0 {
		t.Fatalf("a difference inside the grace period is a race, not a defect: %+v", report)
	}
	// The log catches up with the same change: the two agree again.
	fixture.cut(logChange{Kind: kindDomain, Key: "one.test", Body: moved.split(defaults)[len(moved.split(defaults))-1].Body})
	c.followChangeLog(time.Now())
	c.effectiveState(ahead)
	if report := c.logApply.report; report.Equal != 1 || report.ArtifactAhead != 0 {
		t.Fatalf("the log must catch up: %+v", report)
	}
}

func TestADifferenceThatDoesNotResolveIsReported(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	now := time.Now()
	c.logApply.now = func() time.Time { return now }
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(d.split(defaults)...)
	moved := d
	moved.Origin = "origin-other"
	s := artifactState(t, defaults, 1, moved)
	c.noteAssignments(s)
	c.followChangeLog(now)
	c.effectiveState(s)
	if c.logApply.report.Differences != 0 {
		t.Fatal("a fresh difference is inside the grace period")
	}
	now = now.Add(shadowGrace + time.Second)
	c.effectiveState(s)
	report := c.logApply.report
	if report.Differences != 1 || len(report.Samples) != 1 || !strings.Contains(report.Samples[0], "one.test") {
		t.Fatalf("a difference that outlives the grace period while the log is fully applied must be reported: %+v", report)
	}
	status := c.logStatus()
	if status["differences"] != 1 || status["applied_sequence"] != fixture.last {
		t.Fatalf("the heartbeat must carry the result: %+v", status)
	}
}

func TestOnlyAssignedDomainsHoldABodyUntilTheyAreAssigned(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	mine := domainFixture{Name: "mine.test", ID: 1, Hostnames: []string{"www.mine.test"}, Origin: "origin-a", Certificate: "cert-mine"}
	other := domainFixture{Name: "other.test", ID: 2, Hostnames: []string{"www.other.test"}, Origin: "origin-b", Certificate: "cert-other"}
	fixture.cut(append(mine.split(defaults), other.split(defaults)...)...)
	s := artifactState(t, defaults, 1, mine)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	if _, ok := heldDomain(t, c.logApply.applier, "mine.test"); !ok {
		t.Fatal("an assigned domain must be held")
	}
	if _, ok := heldDomain(t, c.logApply.applier, "other.test"); ok {
		t.Fatal("a domain this host does not serve must not be fetched")
	}
	view, done, _ := c.logApply.applier.view()
	if _, _, ok := view.resolve(kindCertificate, "cert-other"); ok {
		done()
		t.Fatal("the certificate of an unassigned domain must not be fetched")
	}
	done()
	// The domain is assigned later: its body and certificate are fetched without any new entry.
	s = artifactState(t, defaults, 2, mine, other)
	c.noteAssignments(s)
	c.completeLogBodies()
	c.completeLogBodies()
	if _, ok := heldDomain(t, c.logApply.applier, "other.test"); !ok {
		t.Fatal("a newly assigned domain must be completed from the log")
	}
	c.effectiveState(s)
	if report := c.logApply.report; report.Equal != 2 {
		t.Fatalf("both domains must agree with their artifacts: %+v", report)
	}
}

func TestACertificateRenewalReplacesTheHeldCertificate(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Certificate: "cert-one"}
	fixture.cut(d.split(defaults)...)
	s := artifactState(t, defaults, 1, d)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	c.effectiveState(s)
	renewed := d.certificateObject()
	renewed["certificate_pem"] = "-----BEGIN CERTIFICATE-----\nrenewed\n-----END CERTIFICATE-----"
	fixture.cut(logChange{Kind: kindCertificate, Key: "cert-one", Body: renewed})
	c.followChangeLog(time.Now())
	effective := c.effectiveState(s)
	if !strings.Contains(string(effective.Domains["1"]), "renewed") {
		t.Fatal("the renewed certificate must reach the domain through the log alone")
	}
}

func TestARejectedEntryIsReportedAndTheArtifactsKeepServing(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(d.split(defaults)...)
	s := artifactState(t, defaults, 1, d)
	c.noteAssignments(s)
	c.followChangeLog(time.Now())
	c.effectiveState(s)
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: map[string]any{"proxy_defaults": map[string]any{}}})
	c.followChangeLog(time.Now())
	if c.logApply.applier.position().Sequence != fixture.last {
		t.Fatal("the position moves past a segment whose only entry was rejected")
	}
	effective := c.effectiveState(s)
	if string(effective.Domains["1"]) != string(s.Domains["1"]) {
		t.Fatal("the platform defaults keep their previous record, so the domain is unchanged")
	}
	status := c.logStatus()
	if status["entries_rejected"] != uint64(1) || status["rejection"] == nil || !strings.Contains(status["rejection"].(string), kindPlatformDefaults) {
		t.Fatalf("the rejection must be reported: %v", status)
	}
}

func TestASegmentThatSkipsItsPredecessorStallsTheApplyAndBacksOff(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	d := domainFixture{Name: "one.test", ID: 1, Hostnames: []string{"www.one.test"}, Origin: "origin-a", Inherits: true}
	fixture.cut(d.split(defaults)...)
	c.followChangeLog(time.Now())
	good := c.logApply.applier.position()
	// The control plane's list jumps over a segment: the one in the middle is never offered.
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-skipped", false)})
	fixture.list = fixture.list[:1]
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-later", false)})
	fixture.list = []segmentRange{fixture.list[len(fixture.list)-1]}
	c.followChangeLog(time.Now())
	if c.logApply.applier.position() != good {
		t.Fatal("a segment that does not follow the applied position must not be applied")
	}
	if sequence, _ := c.changeLogVerifiedSequence(); sequence != good.Sequence {
		t.Fatalf("the verified position must not move past a segment that was not applied: %d", sequence)
	}
}

// The cells serve what the log built: a platform change that no artifact carries reaches the store through one
// activation, and the artifact state on disk is not touched.
func TestAnActivationFromTheLogWritesTheStoreAndLeavesTheArtifactsAlone(t *testing.T) {
	defaults := platformDefaults("x-cdnf", false)
	fixture := newLogFixture(t)
	c := agentWithLog(t, fixture)
	c.runtimeDir, c.cellAssignments = c.dir+"/runtime", map[string]string{"cell-01": "shared"}
	c.storeDir, c.storeMapBytes = c.dir+"/store", 64<<20
	var domains []domainFixture
	var changes []logChange
	for index := 0; index < 10; index++ {
		d := domainFixture{Name: fmt.Sprintf("d%d.test", index), ID: index + 1, Hostnames: []string{fmt.Sprintf("www.d%d.test", index)}, Origin: "origin-a", Inherits: true}
		domains = append(domains, d)
		changes = append(changes, d.split(defaults)...)
	}
	fixture.cut(changes...)
	s := artifactState(t, defaults, 5, domains...)
	if err := c.activate(s); err != nil {
		t.Fatal(err)
	}
	c.followChangeLog(time.Now())
	c.refreshFromLog()
	read := func() string {
		config, err := readRuntimeStoreHost(c.storeDir, "cell-01", "www.d3.test")
		if err != nil || config == nil {
			t.Fatalf("host not in the store: %v %v", config, err)
		}
		return config["settings"].(map[string]any)["public_headers"].(map[string]any)["prefix"].(string)
	}
	if read() != "x-cdnf" {
		t.Fatal("before the change the store holds the artifact value")
	}
	before, _ := c.loadStoredState()
	fixture.cut(logChange{Kind: kindPlatformDefaults, Key: "proxy", Body: platformDefaults("x-changed", false)})
	c.followChangeLog(time.Now())
	c.refreshFromLog()
	if read() != "x-changed" {
		t.Fatal("the store must hold the value the log carried")
	}
	after, _ := c.loadStoredState()
	if after.Sequence != before.Sequence || len(after.Domains) != len(before.Domains) || string(after.Domains["4"]) != string(before.Domains["4"]) {
		t.Fatal("the artifact state must not change")
	}
	if status := c.logStatus(); status["applied_sequence"] != fixture.last || status["log_ahead"] != 10 {
		t.Fatalf("the heartbeat section must report the applied sequence and the comparison: %v", status)
	}
}
