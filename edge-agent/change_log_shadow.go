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
	shadowGrace       = 30 * time.Second
	shadowSampleLimit = 5
	// maximumRefusedReported bounds the refused entries a heartbeat lists; beyond it the control plane stops acknowledging by sequence.
	maximumRefusedReported = 20
	logApplyRetryFirst     = 30 * time.Second
	logApplyRetryMaximum   = 5 * time.Minute
)

type domainDecision struct {
	placementDigest  string
	artifactDigest   string
	artifactRevision uint64
	domainDigest     string
	generation       uint64
	outcome          string
	// name is the domain the artifact names, kept so an unchanged artifact is not parsed again.
	name        string
	pinnedSince time.Time
	used        json.RawMessage
	difference  string
	placement   domainPlacement
}

const (
	outcomeEqual         = "equal"
	outcomeArtifactAhead = "artifact_ahead"
	outcomeLogAhead      = "log_ahead"
	outcomeMissing       = "missing"
	outcomeInvalid       = "invalid"

	logDoesNotCompile = "the log record does not compile: "
)

// shadowReport is what the last comparison found, reported in the heartbeat and in the log.
type shadowReport struct {
	Compared, Equal, ArtifactAhead, LogAhead, Missing, Invalid, Differences, LogOnly int
	Samples                                                                          []string
}

// servedLog is what the cells serve of the log: every entry up to Sequence, except the objects listed as refused.
// Unserved also holds the domains this host serves from an older artifact because the log record cannot be used yet.
// Sequence is zero while the host cannot compute its own placement.
type servedLog struct {
	Sequence uint64
	Unserved []rejectedEntry
	More     bool
}

func (served *servedLog) withhold(entry rejectedEntry) {
	if len(served.Unserved) >= maximumRefusedReported {
		served.More = true
		return
	}
	served.Unserved = append(served.Unserved, entry)
}

type logApplyState struct {
	applier   *logApplier
	assigned  map[string]bool
	decisions map[string]*domainDecision
	// placed is the placement the host computed from the log for every domain whose placement object it holds. A domain
	// with cells is served by this host whether or not an artifact exists for it.
	placed map[string]domainPlacement
	// located says that the log holds this host's own location, so the host can compute placement at all.
	located bool
	// placedGen is the shared generation placed was computed at; zero means every placement has to be computed.
	placedGen uint64
	// placementsChanged names the domains whose placement entry was applied since placed was computed.
	placementsChanged map[string]bool
	logOnly           map[string]*domainDecision
	// pending is what the last comparison would let the host say it serves; served is that of the last activation.
	pending, served servedLog
	reported        map[string]string
	report          shadowReport
	activatedSig    string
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
	directory := filepath.Join(c.dir, logStateDirectory)
	if err := recoverLogState(directory); err != nil {
		return err
	}
	applier, err := openLogApplier(directory, c.id.EdgeID)
	if err != nil {
		return err
	}
	c.logApply = newLogApplyState(applier)
	c.memo = newActivationMemo()
	return nil
}

func newLogApplyState(applier *logApplier) *logApplyState {
	return &logApplyState{applier: applier, assigned: map[string]bool{}, decisions: map[string]*domainDecision{}, logOnly: map[string]*domainDecision{},
		placed: map[string]domainPlacement{}, placementsChanged: map[string]bool{}, reported: map[string]string{}, now: time.Now}
}

func (c *client) logApplyEnabled() bool { return c.logApply != nil }

// logAppliedPosition is where the applied log ends.
func (c *client) logAppliedPosition() chainPosition { return c.logApply.applier.position() }

// logServedSequence is the applied sequence the last activation was built from: what the cells serve. It is zero while
// placement is not published to the log.
func (c *client) logServedSequence() uint64 { return c.logApply.served.Sequence }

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
	result, err := state.applier.applySegment(segment, state.serves, fetch)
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
	for _, entry := range segment.Entries {
		if entry.Kind == kindPlacement {
			state.placementsChanged[entry.Key] = true
		}
	}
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

// serves says whether this host serves a domain: an artifact names it, or the placement computed from the log gives it cells.
func (state *logApplyState) serves(name string) bool {
	return state.assigned[name] || len(state.placed[name].Cells) > 0
}

// refreshPlacements computes the cells and country this host gives every domain whose placement object is held. A change to
// this host's location, a pool, or a platform default computes them all again; otherwise only the domains whose
// placement entry was applied since the last time.
func (c *client) refreshPlacements(view *logView, generation uint64) error {
	state := c.logApply
	if state.placedGen == generation && len(state.placementsChanged) == 0 {
		return nil
	}
	body := view.stored(objectID(kindEdgeLocation, c.id.EdgeID))
	location, err := decodeEdgeLocation(c.id.EdgeID, body.body)
	if !body.ok || err != nil {
		state.placed, state.located, state.placedGen, state.placementsChanged = map[string]domainPlacement{}, false, generation, map[string]bool{}
		return nil
	}
	showPop := false
	if _, defaults, ok := view.resolve(kindPlatformDefaults, "proxy"); ok {
		if object, err := decodeObject(defaults); err == nil {
			showPop, _ = asMap(object["public_headers"])["show_pop_location"].(bool)
		}
	}
	country := publicCountry(location, showPop)
	replicas := func(pool string) (int, bool) {
		_, body, ok := view.resolve(kindPool, pool)
		if !ok {
			return 0, false
		}
		object, err := decodeObject(body)
		if err != nil {
			return 0, false
		}
		count, ok := object["replicas_per_edge"].(float64)
		return int(count), ok
	}
	placed, names := state.placed, state.placementsChanged
	if state.placedGen != generation {
		heads, err := view.read.entries(logHeadsDatabase, false)
		if err != nil {
			return err
		}
		placed, names = map[string]domainPlacement{}, map[string]bool{}
		for id := range heads {
			if name, found := strings.CutPrefix(id, kindPlacement+"\x00"); found {
				names[name] = true
			}
		}
	}
	for name := range names {
		delete(placed, name)
		held := view.stored(objectID(kindPlacement, name))
		if !held.ok {
			continue
		}
		placement, err := decodePlacement(name, held.body)
		if err != nil {
			continue
		}
		placed[name] = domainPlacement{Revision: placement.Revision, Cells: computeCells(placement, location, replicas), Pop: country}
	}
	state.placed, state.located, state.placedGen, state.placementsChanged = placed, true, generation, map[string]bool{}
	return nil
}

// addLogOnlyDomains adds the domains this host serves from the log alone: they have a placement that gives this host
// cells and no artifact. A record that cannot be built is reported and left out.
func (c *client) addLogOnlyDomains(view *logView, s state, effective *state, report *shadowReport, used *[]string, generation, sequence uint64) {
	state := c.logApply
	artifactNames := make(map[string]bool, len(s.Domains))
	for _, raw := range s.Domains {
		artifactNames[domainNameOf(raw)] = true
	}
	names := make([]string, 0)
	for name, placement := range state.placed {
		if len(placement.Cells) > 0 && !artifactNames[name] {
			names = append(names, name)
		}
	}
	sort.Strings(names)
	for _, name := range names {
		decision := state.decideLogOnly(view, name, state.placed[name], generation)
		switch decision.outcome {
		case outcomeLogAhead:
			report.LogOnly++
			effective.Domains["log:"+name] = decision.used
			sum := sha256.Sum256(decision.used)
			*used = append(*used, "log:"+name+"="+hex.EncodeToString(sum[:8]))
			delete(state.reported, "log:"+name)
		case outcomeInvalid:
			report.Invalid++
			report.Differences++
			if len(report.Samples) < shadowSampleLimit {
				report.Samples = append(report.Samples, name+": "+decision.difference)
			}
			if state.reported["log:"+name] != decision.difference {
				state.reported["log:"+name] = decision.difference
				logger.Error("a domain placed on this host by the change log could not be built", "event", "change_log_shadow_difference", "edge_id", c.id.EdgeID,
					"error_code", "change_log_shadow_difference", "domain", name, "outcome", decision.outcome, "difference", decision.difference)
			}
		default:
			report.Missing++
		}
		if decision.outcome != outcomeLogAhead {
			state.pending.withhold(rejectedEntry{Sequence: sequence, Kind: kindDomain, Key: name})
		}
	}
	for name := range state.logOnly {
		if _, present := state.placed[name]; !present || artifactNames[name] || len(state.placed[name].Cells) == 0 {
			delete(state.logOnly, name)
			delete(state.reported, "log:"+name)
		}
	}
}

// decideLogOnly builds the record of a domain this host serves without an artifact.
func (state *logApplyState) decideLogOnly(view *logView, name string, placement domainPlacement, generation uint64) *domainDecision {
	domainDigest := view.head(objectID(kindDomain, name))
	placementDigest := view.head(objectID(kindPlacement, name))
	previous := state.logOnly[name]
	// A record that was missing or refused is looked at again: its body can arrive without a new entry.
	if previous != nil && previous.outcome == outcomeLogAhead && previous.domainDigest == domainDigest && previous.placementDigest == placementDigest && previous.generation == generation &&
		reflect.DeepEqual(previous.placement, placement) {
		return previous
	}
	next := &domainDecision{domainDigest: domainDigest, placementDigest: placementDigest, generation: generation, placement: placement}
	state.logOnly[name] = next
	_, record, held := view.resolve(kindDomain, name)
	if !held {
		next.outcome = outcomeMissing
		return next
	}
	snapshot, _, err := rehydrateDomain(record, view, placement)
	if err != nil {
		next.outcome, next.difference = outcomeInvalid, err.Error()
		return next
	}
	raw, err := json.Marshal(snapshot)
	if err != nil {
		next.outcome, next.difference = outcomeInvalid, err.Error()
		return next
	}
	if _, _, err := compileRuntime(singleDomainState(raw), nil); err != nil {
		next.outcome, next.difference = outcomeInvalid, logDoesNotCompile+err.Error()
		return next
	}
	next.outcome, next.used = outcomeLogAhead, raw
	return next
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
	names := make([]string, 0, len(state.assigned)+len(state.placed))
	for name := range state.assigned {
		names = append(names, name)
	}
	for name, placement := range state.placed {
		if !state.assigned[name] && len(placement.Cells) > 0 {
			names = append(names, name)
		}
	}
	wanted, err := state.applier.missingBodies(state.serves, names)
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
	if err := c.refreshPlacements(view, generation); err != nil {
		logger.Warn("placement could not be computed from the change log; the artifacts are used", "event", "change_log_view_failed", "edge_id", c.id.EdgeID, "error", err.Error())
		return s
	}
	state.pending = servedLog{}
	if refused, err := readRefusals(view.read); err != nil {
		state.pending.More = true
	} else if state.located {
		state.pending.Sequence, state.pending.More = position.Sequence, refused.More
		for _, id := range sortedKeys(refused.Entries) {
			state.pending.withhold(refused.Entries[id])
		}
	}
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
		name := decision.name
		if state.located && !state.servesLogRevision(name, decision) {
			state.pending.withhold(rejectedEntry{Sequence: position.Sequence, Kind: kindDomain, Key: name})
		}
		unresolved := decision.outcome == outcomeInvalid || (decision.outcome == outcomeArtifactAhead && settled && now.Sub(decision.pinnedSince) >= shadowGrace)
		if unresolved {
			report.Differences++
			if len(report.Samples) < shadowSampleLimit {
				report.Samples = append(report.Samples, name+": "+decision.difference)
			}
			if state.reported[key] != decision.difference {
				state.reported[key] = decision.difference
				logger.Error("the change log and the artifacts disagree about a domain", "event", "change_log_shadow_difference", "edge_id", c.id.EdgeID,
					"error_code", "change_log_shadow_difference", "domain", name, "outcome", decision.outcome, "difference", decision.difference)
			}
		} else {
			delete(state.reported, key)
		}
	}
	c.addLogOnlyDomains(view, s, &effective, &report, &used, generation, position.Sequence)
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

// servesLogRevision says whether the host serves a domain at least at the revision its placement entry carries: from an
// artifact of that revision or a later one, or from the log record built at the computed placement.
func (state *logApplyState) servesLogRevision(name string, decision *domainDecision) bool {
	placement, held := state.placed[name]
	if !held {
		return false
	}
	if decision.artifactRevision >= placement.Revision {
		return true
	}
	return len(placement.Cells) > 0 && (decision.outcome == outcomeLogAhead || decision.outcome == outcomeEqual)
}

// decide compares one domain's artifact with the log record the applied log holds for it.
func (state *logApplyState) decide(view *logView, key string, raw json.RawMessage, generation uint64, now time.Time) *domainDecision {
	previous := state.decisions[key]
	artifactDigest := digest(raw)
	var name string
	if previous != nil && previous.artifactDigest == artifactDigest {
		name = previous.name
	} else {
		name = domainNameOf(raw)
	}
	head := view.head(objectID(kindDomain, name))
	placementDigest := view.head(objectID(kindPlacement, name))
	if previous != nil && previous.artifactDigest == artifactDigest && previous.domainDigest == head && previous.generation == generation && previous.placementDigest == placementDigest &&
		(previous.outcome == outcomeEqual || previous.outcome == outcomeLogAhead) {
		return previous
	}
	next := &domainDecision{name: name, artifactDigest: artifactDigest, domainDigest: head, generation: generation, placementDigest: placementDigest}
	state.decisions[key] = next
	artifact, err := placementOf(raw)
	if err != nil {
		next.outcome, next.difference = outcomeInvalid, "the artifact is unreadable: "+err.Error()
		return next
	}
	next.artifactRevision = artifact.Revision
	_, record, held := view.resolve(kindDomain, name)
	if !held {
		next.outcome = outcomeMissing
		return next
	}
	// A placement from the log carries a revision, so where both are held the newer one decides. At the same revision
	// the artifact's cells stand, because the control plane planned them; computing others is a difference to report.
	placement := artifact
	computed, placed := state.placed[name]
	placed = placed && len(computed.Cells) > 0
	if placed && computed.Revision > artifact.Revision {
		placement = computed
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
	equal, difference := canonicalEqual(raw, rehydrated), ""
	if !equal {
		equal, difference = sameRecords(raw, rehydrated)
	}
	if equal && placed && computed.Revision == artifact.Revision && !sameCells(computed.Cells, artifact.Cells) {
		equal, difference = false, fmt.Sprintf("the computed cells are %s and the artifact's are %s", strings.Join(computed.Cells, " "), strings.Join(artifact.Cells, " "))
		next.outcome, next.difference, next.pinnedSince = outcomeArtifactAhead, difference, now
		if previous != nil && previous.outcome == outcomeArtifactAhead && previous.difference == difference {
			next.pinnedSince = previous.pinnedSince
		}
		return next
	}
	if equal {
		next.outcome = outcomeEqual
		return next
	}
	next.difference = difference
	pinned := now
	if previous != nil && previous.outcome == outcomeArtifactAhead && previous.artifactDigest == artifactDigest && previous.domainDigest == head && previous.generation == generation {
		pinned = previous.pinnedSince
	}
	switch {
	case strings.HasPrefix(difference, logDoesNotCompile):
		next.outcome = outcomeInvalid
	case placed && computed.Revision > artifact.Revision:
		next.outcome, next.used = outcomeLogAhead, rehydrated
	case placed && computed.Revision < artifact.Revision:
		// The log has not reached the revision the artifact delivered.
		next.outcome, next.pinnedSince = outcomeArtifactAhead, pinned
	case previous == nil || previous.artifactDigest != artifactDigest:
		// The artifact is the one that moved: the log has not caught up yet.
		next.outcome, next.pinnedSince = outcomeArtifactAhead, now
	case previous.outcome == outcomeArtifactAhead && previous.domainDigest == head && previous.generation == generation:
		next.outcome, next.pinnedSince = outcomeArtifactAhead, pinned
	default:
		// The artifact is unchanged and the log moved: the log carries a change the artifacts have not delivered.
		next.outcome, next.used = outcomeLogAhead, rehydrated
	}
	return next
}

func sameCells(left, right []string) bool {
	a, b := append([]string{}, left...), append([]string{}, right...)
	sort.Strings(a)
	sort.Strings(b)
	return reflect.DeepEqual(a, b)
}

func singleDomainState(raw json.RawMessage) state {
	return state{Domains: map[string]json.RawMessage{"validate": raw}}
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
		return false, logDoesNotCompile + err.Error()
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
		// The cells already serve everything the log holds, so nothing has to be written to serve this sequence.
		state.served = state.pending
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
		c.logApply.served = c.logApply.pending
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
	status["log_only"] = report.LogOnly
	list := make([]map[string]any, 0, len(state.served.Unserved))
	for _, entry := range state.served.Unserved {
		list = append(list, map[string]any{"sequence": entry.Sequence, "kind": truncateText(entry.Kind, 32), "key": truncateText(entry.Key, 255)})
	}
	status["refused"] = list
	status["refused_more"] = state.served.More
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
