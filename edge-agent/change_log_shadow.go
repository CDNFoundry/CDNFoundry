//go:build cgo

package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"time"
)

// When EDGE_STORE_FROM_CHANGE_LOG is on, the agent builds the host records of the domains it serves from the
// change log it applied, and compares them with the records the per-edge artifacts build. Both paths run on every
// activation in this increment. The artifact path stays the authority wherever the two disagree and the
// artifact is the newer one, so the log can only add changes the artifacts have not delivered yet; and a
// difference that does not resolve is reported, because it means one of the two builders is wrong.

const (
	// A difference older than this, while the log is fully applied, is not a race between the two paths.
	shadowGrace          = 30 * time.Second
	shadowSampleLimit    = 5
	logApplyRetryFirst   = 30 * time.Second
	logApplyRetryMaximum = 5 * time.Minute
)

type domainDecision struct {
	artifactDigest string
	domainDigest   string
	generation     uint64
	outcome        string
	pinnedSince    time.Time
	used           json.RawMessage
	difference     string
}

const (
	outcomeEqual         = "equal"
	outcomeArtifactAhead = "artifact_ahead"
	outcomeLogAhead      = "log_ahead"
	outcomeMissing       = "missing"
	outcomeInvalid       = "invalid"
)

// shadowReport is what the last comparison found, reported in the heartbeat and in the log.
type shadowReport struct {
	Compared, Equal, ArtifactAhead, LogAhead, Missing, Invalid, Differences int
	Samples                                                                 []string
}

type logApplyState struct {
	applier      *logApplier
	assigned     map[string]bool
	decisions    map[string]*domainDecision
	reported     map[string]string
	report       shadowReport
	activatedSig string
	// pendingSignature identifies the log-built domains the last comparison would put into a generation.
	pendingSignature string
	dirty            bool
	rejection        string
	rejected         uint64
	lastRejected     string
	retryAt          time.Time
	retryCount       int
	segments         uint64
	lastApply        applyResult
	headSequence     uint64
	headKnown        bool
	now              func() time.Time
}

// configureLogApply turns on the store filled from the change log. It needs the runtime store and the change
// log follower, because it applies what the follower verified into the store that cells read.
func (c *client) configureLogApply() error {
	if env("EDGE_STORE_FROM_CHANGE_LOG", "false") != "true" {
		return nil
	}
	if c.storeDir == "" {
		return errors.New("EDGE_STORE_FROM_CHANGE_LOG requires EDGE_RUNTIME_STORE=true")
	}
	if !c.changeLog.enabled() {
		return errors.New("EDGE_STORE_FROM_CHANGE_LOG requires EDGE_HUBS, because the agent follows the log it applies")
	}
	applier, err := openLogApplier(filepath.Join(c.dir, "change-log-state"))
	if err != nil {
		return err
	}
	c.logApply = &logApplyState{applier: applier, assigned: map[string]bool{}, decisions: map[string]*domainDecision{}, reported: map[string]string{}, now: time.Now}
	return nil
}

func (c *client) logApplyEnabled() bool { return c.logApply != nil }

// logAppliedPosition is where the applied log ends.
func (c *client) logAppliedPosition() chainPosition { return c.logApply.applier.position() }

func (c *client) logAppliedSequence() (uint64, bool) {
	if c.logApply == nil {
		return 0, false
	}
	return c.logAppliedPosition().Sequence, true
}

// anyLogSource is the first hub that is configured, or the control region.
func (c *client) anyLogSource() relaySource {
	if len(c.changeLog.sources) > 0 {
		return c.changeLog.sources[0]
	}
	return c.changeLog.control
}

// fetchLogObject reads one object, from the source that served the segment first and then from the others.
func (c *client) fetchLogObject(preferred relaySource, digest string) ([]byte, error) {
	f := &c.changeLog
	order := []relaySource{preferred}
	for _, source := range append(append([]relaySource{}, f.sources...), f.control) {
		if source != nil && source.name() != preferred.name() {
			order = append(order, source)
		}
	}
	var failure error
	for _, source := range order {
		ctx, cancel := c.requestContext(hubAttemptTimeout * 2)
		response, err := source.get(ctx, "/edge/v1/change-log/objects/"+digest, maxObjectBytes)
		cancel()
		if err != nil {
			failure = err
			continue
		}
		if err := verifyObject(digest, response.Body); err != nil {
			failure = err
			continue
		}
		return response.Body, nil
	}
	return nil, failure
}

// applyLogSegment applies one verified segment. A nil error means the segment is applied, or already was.
func (c *client) applyLogSegment(source relaySource, segment verifiedSegment) error {
	state := c.logApply
	fetch := func(digest string) ([]byte, error) { return c.fetchLogObject(source, digest) }
	result, err := state.applier.applySegment(segment, func(name string) bool { return state.assigned[name] }, fetch)
	if err != nil {
		if isLogRejection(err) {
			state.rejection = err.Error()
			logger.Error("change log segment rejected; the store stays at the last applied sequence", "event", "change_log_segment_rejected", "edge_id", c.id.EdgeID,
				"error_code", "change_log_segment_rejected", "first_sequence", segment.First, "last_sequence", segment.Last, "error", err.Error())
		} else {
			logger.Warn("change log segment could not be applied; it is tried again", "event", "change_log_apply_failed", "edge_id", c.id.EdgeID,
				"first_sequence", segment.First, "error", err.Error())
		}
		return err
	}
	if result.AlreadyApplied {
		return nil
	}
	state.rejection, state.retryCount, state.dirty = "", 0, true
	state.segments++
	state.lastApply = result
	for _, entry := range result.Rejected {
		state.rejected++
		state.lastRejected = fmt.Sprintf("sequence %d, %s %q: %s", entry.Sequence, entry.Kind, entry.Key, entry.Reason)
		logger.Error("change log entry rejected; the object keeps its previous record", "event", "change_log_entry_rejected", "edge_id", c.id.EdgeID,
			"error_code", "change_log_entry_rejected", "sequence", entry.Sequence, "kind", entry.Kind, "key", entry.Key, "error", entry.Reason)
	}
	logger.Info("change log segment applied", "event", "change_log_segment_applied", "edge_id", c.id.EdgeID, "first_sequence", segment.First, "last_sequence", segment.Last,
		"entries", result.Entries, "objects_fetched", result.Fetched, "tombstones", result.Tombstones, "apply_milliseconds", result.Duration.Milliseconds())
	return nil
}

// logApplyBackoff says whether a rejected segment should be left alone for now.
func (c *client) logApplyBackoff(now time.Time) bool {
	return c.logApply != nil && c.logApply.rejection != "" && now.Before(c.logApply.retryAt)
}

func (c *client) noteLogRejection(now time.Time) {
	state := c.logApply
	state.retryCount++
	state.retryAt = now.Add(min(logApplyRetryMaximum, logApplyRetryFirst<<min(state.retryCount-1, 4)))
}

func domainNameOf(raw json.RawMessage) string {
	var named struct {
		Domain string `json:"domain"`
	}
	_ = json.Unmarshal(raw, &named)
	return named.Domain
}

// noteAssignments records which domains this host serves, from the artifact state.
func (c *client) noteAssignments(s state) {
	state := c.logApply
	assigned := make(map[string]bool, len(s.Domains))
	for _, raw := range s.Domains {
		if name := domainNameOf(raw); name != "" {
			assigned[name] = true
		}
	}
	changed := len(assigned) != len(state.assigned)
	if !changed {
		for name := range assigned {
			if !state.assigned[name] {
				changed = true
				break
			}
		}
	}
	state.assigned = assigned
	if changed {
		state.dirty = true
	}
}

// completeLogBodies fetches the bodies of domains that became assigned after their entry was applied, and the
// certificates they name.
func (c *client) completeLogBodies() {
	state := c.logApply
	names := make([]string, 0, len(state.assigned))
	for name := range state.assigned {
		names = append(names, name)
	}
	wanted, err := state.applier.missingBodies(func(name string) bool { return state.assigned[name] }, names)
	if err != nil || len(wanted) == 0 {
		return
	}
	// Domains first, so the certificates they name are known on the next pass.
	items := map[logWant][]byte{}
	for _, want := range wanted[:min(len(wanted), 500)] {
		body, err := c.fetchLogObject(c.anyLogSource(), want.Digest)
		if err != nil {
			logger.Warn("change log object could not be fetched", "event", "change_log_object_fetch_failed", "edge_id", c.id.EdgeID, "kind", want.Kind, "error", err.Error())
			break
		}
		// A domain record is checked when it is rehydrated; any other object is checked now.
		if want.Kind != kindDomain && validateSharedObject(want.Kind, want.Key, body) != nil {
			continue
		}
		items[want] = body
	}
	if err := state.applier.storeBodies(items); err == nil && len(items) > 0 {
		state.dirty = true
	}
}

// effectiveState returns the state the runtime is compiled from: the artifact state, with the domains where the
// applied log is ahead of the artifacts replaced by the log's version. Decisions are remembered per domain, so an
// activation only rehydrates the domains whose inputs changed.
func (c *client) effectiveState(s state) state {
	if c.logApply == nil {
		return s
	}
	c.noteAssignments(s)
	state := c.logApply
	view, done, err := state.applier.view()
	if err != nil {
		logger.Warn("the applied change log could not be read; the artifacts are used", "event", "change_log_view_failed", "edge_id", c.id.EdgeID, "error", err.Error())
		return s
	}
	defer done()
	position := readAppliedPosition(view.read)
	settled := state.headKnown && position.Sequence >= state.headSequence
	generation := state.applier.sharedGeneration
	now := state.now()
	effective := s
	effective.Domains = make(map[string]json.RawMessage, len(s.Domains))
	report := shadowReport{}
	var used []string
	for key, raw := range s.Domains {
		report.Compared++
		decision := state.decide(view, key, raw, generation, now)
		switch decision.outcome {
		case outcomeEqual:
			report.Equal++
		case outcomeLogAhead:
			report.LogAhead++
		case outcomeMissing:
			report.Missing++
		case outcomeInvalid:
			report.Invalid++
		case outcomeArtifactAhead:
			report.ArtifactAhead++
		}
		if decision.outcome == outcomeLogAhead {
			effective.Domains[key] = decision.used
			sum := sha256.Sum256(decision.used)
			used = append(used, key+"="+hex.EncodeToString(sum[:8]))
		} else {
			effective.Domains[key] = raw
		}
		unresolved := decision.outcome == outcomeInvalid || (decision.outcome == outcomeArtifactAhead && settled && now.Sub(decision.pinnedSince) >= shadowGrace)
		if unresolved {
			report.Differences++
			if len(report.Samples) < shadowSampleLimit {
				report.Samples = append(report.Samples, domainNameOf(raw)+": "+decision.difference)
			}
			if state.reported[key] != decision.difference {
				state.reported[key] = decision.difference
				logger.Error("the change log and the artifacts disagree about a domain", "event", "change_log_shadow_difference", "edge_id", c.id.EdgeID,
					"error_code", "change_log_shadow_difference", "domain", domainNameOf(raw), "outcome", decision.outcome, "difference", decision.difference)
			}
		} else {
			delete(state.reported, key)
		}
	}
	sort.Strings(report.Samples)
	state.report = report
	sort.Strings(used)
	sum := sha256.Sum256([]byte(strings.Join(used, ",")))
	state.pendingSignature = hex.EncodeToString(sum[:])
	for key := range state.decisions {
		if _, present := s.Domains[key]; !present {
			delete(state.decisions, key)
			delete(state.reported, key)
		}
	}
	return effective
}

// decide compares one domain's artifact with the log record the applied log holds for it.
func (state *logApplyState) decide(view *logView, key string, raw json.RawMessage, generation uint64, now time.Time) *domainDecision {
	previous := state.decisions[key]
	artifactDigest := digest(raw)
	name := domainNameOf(raw)
	head := view.head(objectID(kindDomain, name))
	if previous != nil && previous.artifactDigest == artifactDigest && previous.domainDigest == head && previous.generation == generation &&
		(previous.outcome == outcomeEqual || previous.outcome == outcomeLogAhead) {
		return previous
	}
	next := &domainDecision{artifactDigest: artifactDigest, domainDigest: head, generation: generation}
	state.decisions[key] = next
	_, record, held := view.resolve(kindDomain, name)
	if !held {
		next.outcome = outcomeMissing
		return next
	}
	placement, err := placementOf(raw)
	if err != nil {
		next.outcome, next.difference = outcomeInvalid, "the artifact is unreadable: "+err.Error()
		return next
	}
	snapshot, _, err := rehydrateDomain(record, view, placement)
	if err != nil {
		next.outcome, next.difference = outcomeInvalid, err.Error()
		return next
	}
	rehydrated, err := json.Marshal(snapshot)
	if err != nil {
		next.outcome, next.difference = outcomeInvalid, err.Error()
		return next
	}
	if canonicalEqual(raw, rehydrated) {
		next.outcome = outcomeEqual
		return next
	}
	equal, difference := sameRecords(raw, rehydrated)
	if equal {
		next.outcome = outcomeEqual
		return next
	}
	next.difference = difference
	switch {
	case previous == nil || previous.artifactDigest != artifactDigest:
		// The artifact is the one that moved: the log has not caught up yet.
		next.outcome, next.pinnedSince = outcomeArtifactAhead, now
	case previous.outcome == outcomeArtifactAhead && previous.domainDigest == head && previous.generation == generation:
		next.outcome, next.pinnedSince = outcomeArtifactAhead, previous.pinnedSince
	default:
		// The artifact is unchanged and the log moved: the log carries a change the artifacts have not delivered.
		next.outcome, next.used = outcomeLogAhead, rehydrated
	}
	return next
}

// sameRecords compiles both snapshots exactly as an activation does and compares what the cells would hold.
func sameRecords(artifact, logBuilt json.RawMessage) (bool, string) {
	// A stand-in key per certificate makes the certificate records part of the comparison.
	keys := map[string]string{}
	for _, raw := range []json.RawMessage{artifact, logBuilt} {
		ids, _ := requiredCertificateIDs(state{Domains: map[string]json.RawMessage{"a": raw}})
		for _, id := range ids {
			keys[id] = "comparison-key"
		}
	}
	left, _, err := compileRuntime(state{Domains: map[string]json.RawMessage{"a": artifact}}, keys)
	if err != nil {
		return false, "the artifact does not compile: " + err.Error()
	}
	right, _, err := compileRuntime(state{Domains: map[string]json.RawMessage{"a": logBuilt}}, keys)
	if err != nil {
		return false, "the log record does not compile: " + err.Error()
	}
	delete(left, "sequence")
	delete(right, "sequence")
	delete(left, "dataset_versions")
	delete(right, "dataset_versions")
	if reflect.DeepEqual(left, right) {
		return true, ""
	}
	return false, firstDifference("", left, right)
}

// firstDifference names the first path at which two decoded documents differ, in a stable order.
func firstDifference(path string, left, right any) string {
	a, aOK := left.(map[string]any)
	b, bOK := right.(map[string]any)
	if aOK && bOK {
		keys := map[string]bool{}
		for key := range a {
			keys[key] = true
		}
		for key := range b {
			keys[key] = true
		}
		names := make([]string, 0, len(keys))
		for key := range keys {
			names = append(names, key)
		}
		sort.Strings(names)
		for _, key := range names {
			if reflect.DeepEqual(a[key], b[key]) {
				continue
			}
			return firstDifference(strings.TrimPrefix(path+"."+key, "."), a[key], b[key])
		}
	}
	if path == "" {
		path = "(document)"
	}
	return fmt.Sprintf("%s differs", path)
}

// refreshFromLog compiles a new runtime generation when the applied log changed what the cells should serve and
// the artifacts did not deliver it. The artifact state is not touched.
func (c *client) refreshFromLog() {
	state := c.logApply
	if state == nil || !state.dirty {
		return
	}
	current, err := c.loadStoredState()
	if err != nil {
		return
	}
	state.dirty = false
	c.effectiveState(current)
	c.completeLogBodies()
	if state.pendingSignature == state.activatedSig {
		return
	}
	if err := c.activate(current); err != nil {
		logger.Warn("a runtime generation from the change log could not be activated; the previous one keeps serving", "event", "change_log_activation_failed", "edge_id", c.id.EdgeID, "error", err.Error())
		state.dirty = true
	}
}

// afterActivation remembers which log-built domains the last activation used.
func (c *client) afterActivation() {
	if c.logApply != nil {
		c.logApply.activatedSig = c.logApply.pendingSignature
	}
}

// logStatus is the change log section of the heartbeat.
func (c *client) logStatus() map[string]any {
	state := c.logApply
	if state == nil {
		return nil
	}
	report := state.report
	status := map[string]any{
		"applied_sequence": c.logAppliedPosition().Sequence, "segments_applied": state.segments,
		"compared": report.Compared, "equal": report.Equal, "artifact_ahead": report.ArtifactAhead, "log_ahead": report.LogAhead,
		"missing": report.Missing, "invalid": report.Invalid, "differences": report.Differences,
	}
	status["entries_rejected"] = state.rejected
	if state.rejection != "" {
		status["rejection"] = truncateText(state.rejection, 500)
	} else if state.lastRejected != "" {
		status["rejection"] = truncateText(state.lastRejected, 500)
	}
	if len(report.Samples) > 0 {
		status["samples"] = report.Samples
	}
	return status
}

func truncateText(text string, limit int) string {
	if len(text) <= limit {
		return text
	}
	return text[:limit]
}

// noteLogHead records how far the control plane says the log reaches, so a comparison knows whether the log is fully applied.
func (c *client) noteLogHead(sequence uint64) {
	if c.logApply != nil {
		c.logApply.headSequence, c.logApply.headKnown = max(c.logApply.headSequence, sequence), true
	}
}
