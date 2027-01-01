package main

import (
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// An agent that is given a hub list follows the signed change log: it reads new segments from its first hub,
// then its second, then the control region, verifies each one against the platform public key and the chain,
// and records the last sequence it verified. This increment does not apply the log to serving: the artifact
// path keeps serving exactly as before, and a hub that fails only adds latency.

const (
	changeLogPositionFile = "change-log-position.json"
	hubAttemptTimeout     = 4 * time.Second
	hubBackoffFirst       = 30 * time.Second
	hubBackoffMaximum     = 5 * time.Minute
)

type sourceFailure struct {
	until time.Time
	count int
}

type changeLogFollower struct {
	hubs    []hubEndpoint
	roots   *x509.CertPool
	sources []relaySource
	control relaySource
	// fixed holds sources set by a test; the real clients are then not built.
	fixed       bool
	builtFor    string
	position    chainPosition
	loaded      bool
	failures    map[string]sourceFailure
	refused     uint64
	lastSource  string
	lastRefusal string
	// head is the newest sequence a source named, and contactAt when it last answered; route health reads both.
	head      uint64
	contactAt time.Time
	// A snapshot that was missing or refused is not asked for again before this.
	snapshotRetryAt  time.Time
	snapshotFailures int
}

// A store filled from the log applies each verified segment before the position moves, so the position is the
// applied position and a segment that cannot be applied is fetched again.

func (f *changeLogFollower) enabled() bool { return len(f.hubs) > 0 }

// configureChangeLog reads EDGE_HUBS and the identity authority certificate used to check hub certificates.
func (c *client) configureChangeLog() error {
	hubs, err := parseHubs(env("EDGE_HUBS", ""))
	if err != nil {
		return err
	}
	if len(hubs) == 0 {
		return nil
	}
	roots, err := c.identityRoots(required("EDGE_IDENTITY_CA_CERTIFICATE"))
	if err != nil {
		return err
	}
	c.changeLog = changeLogFollower{hubs: hubs, roots: roots, failures: map[string]sourceFailure{}}
	return nil
}

func (c *client) changeLogVerifiedSequence() (uint64, bool) {
	if !c.changeLog.enabled() {
		return 0, false
	}
	c.loadChangeLogPosition()
	return c.changeLog.position.Sequence, true
}

// changeLogSource names where the last successful read came from: a hub's edge ID, or "control" when the
// control plane answered after every hub failed or was in back-off. It is empty until a read has succeeded.
func (c *client) changeLogSource() (string, bool) {
	if !c.changeLog.enabled() || c.changeLog.lastSource == "" {
		return "", false
	}
	return strings.TrimPrefix(c.changeLog.lastSource, "hub "), true
}

func (c *client) loadChangeLogPosition() {
	f := &c.changeLog
	if f.loaded {
		return
	}
	f.loaded = true
	defer c.resumePosition()
	body, err := os.ReadFile(filepath.Join(c.dir, changeLogPositionFile))
	if err != nil {
		return
	}
	var stored chainPosition
	if json.Unmarshal(body, &stored) == nil && (stored.Digest == "" || hexDigest.MatchString(stored.Digest)) {
		f.position = stored
	}
}

// resumePosition starts reading where the applied log ends, which is behind the verified position when the
// mode was just turned on or the agent stopped between applying a segment and recording it.
func (c *client) resumePosition() {
	if c.logApplyEnabled() {
		c.changeLog.position = c.logAppliedPosition()
	}
}

// prepareSources builds the hub clients, and rebuilds them when the identity certificate, the identity authorities or the
// control address list changed, so a renewed certificate is used on the next request.
func (c *client) prepareSources() error {
	f := &c.changeLog
	sum := sha256.Sum256([]byte(c.id.Certificate + "|" + c.controlRoute.Checksum + "|" + c.identityAuthoritiesChecksum()))
	key := hex.EncodeToString(sum[:])
	if f.builtFor == key {
		return nil
	}
	certificate, err := tls.X509KeyPair([]byte(c.id.Certificate), []byte(c.id.PrivateKey))
	if err != nil {
		return err
	}
	if held := c.heldIdentityAuthorities(); held != nil {
		f.roots = held.pool
	}
	f.sources = f.sources[:0]
	for _, hub := range f.hubs {
		f.sources = append(f.sources, &hubSource{ID: hub.ID, URL: hub.URL, client: hubClientFor(hub, certificate, f.roots)})
	}
	if control, ok := f.control.(*controlSource); ok {
		control.refresh(c)
	} else {
		f.control = newControlSource(c)
	}
	f.builtFor = key
	return nil
}

// followChangeLog runs once per synchronization pass. It never returns an error to the caller: following the
// log must not change how the agent serves or how often it polls.
func (c *client) followChangeLog(now time.Time) {
	f := &c.changeLog
	if !f.enabled() {
		return
	}
	c.loadChangeLogPosition()
	if c.logApplyBackoff(now) {
		return
	}
	if f.fixed {
		// sources were set directly
	} else if err := c.prepareSources(); err != nil {
		logger.Warn("change log sources could not be prepared", "event", "change_log_follow_failed", "edge_id", c.id.EdgeID, "error", err.Error())
		return
	}
	type attempt struct {
		source  relaySource
		timeout time.Duration
	}
	var order []attempt
	for _, source := range f.sources {
		if failure, down := f.failures[source.name()]; !down || !now.Before(failure.until) {
			order = append(order, attempt{source, hubAttemptTimeout})
		}
	}
	order = append(order, attempt{f.control, relayRequestTimeout})
	for _, next := range order {
		err := c.followFrom(next.source, next.timeout)
		if err != nil && isLogRejection(err) {
			// Every source holds the same signed bytes, so another source cannot help and none is blamed.
			logger.Warn("change log segment not applied; the store keeps the last applied sequence", "event", "change_log_apply_stalled", "edge_id", c.id.EdgeID, "source", next.source.name(), "error", err.Error())
			return
		}
		if err == nil {
			delete(f.failures, next.source.name())
			if f.lastSource != next.source.name() {
				logger.Info("change log source changed", "event", "change_log_source_changed", "edge_id", c.id.EdgeID, "source", next.source.name())
				f.lastSource = next.source.name()
			}
			return
		}
		failure := f.failures[next.source.name()]
		failure.count++
		failure.until = now.Add(min(hubBackoffMaximum, hubBackoffFirst<<min(failure.count-1, 4)))
		f.failures[next.source.name()] = failure
		logger.Warn("change log source failed; trying the next", "event", "change_log_source_failed", "edge_id", c.id.EdgeID, "source", next.source.name(), "error", err.Error())
	}
}

// followFrom reads one batch from one source. Every segment is verified before the position moves, and a
// segment that fails verification fails the source: it must not be trusted for later segments either.
func (c *client) followFrom(source relaySource, timeout time.Duration) error {
	f := &c.changeLog
	// A reader that holds nothing starts from the newest snapshot, when the platform writes one.
	if f.position.Sequence == 0 {
		c.trySnapshot(source, timeout)
	}
	ctx, cancel := c.requestContext(timeout)
	response, err := source.get(ctx, formatListPath(f.position.Sequence, 0), maxListBytes)
	cancel()
	if err != nil {
		return err
	}
	f.contactAt = time.Now()
	if response.Status == http.StatusNotModified {
		f.head = f.position.Sequence
		c.noteLogHead(f.position.Sequence)
		return nil
	}
	var list segmentList
	if err := json.Unmarshal(response.Body, &list); err != nil {
		return errors.New("segment list is not valid JSON")
	}
	if list.KeyRotation != nil {
		if err := c.noteRotation(list.KeyRotation.PublicKey, list.KeyRotation.Endorsement); err != nil {
			logger.Warn("change log signing key endorsement refused", "event", "change_log_endorsement_refused", "edge_id", c.id.EdgeID, "error", err.Error())
		}
	}
	if list.Head != nil {
		f.head = list.Head.LastSequence
		c.noteLogHead(list.Head.LastSequence)
		// Far behind: the next pass reads what follows the snapshot.
		if list.Head.LastSequence > f.position.Sequence+snapshotBehind && c.trySnapshot(source, timeout) {
			return nil
		}
	}
	for _, descriptor := range list.Data {
		if err := checkChain(f.position, descriptor); err != nil {
			// The segments between were removed by retention: a snapshot stands for them.
			if c.trySnapshot(source, timeout) {
				return nil
			}
			return c.refuse(source, descriptor.First, err)
		}
		ctx, cancel := c.requestContext(timeout * 2)
		body, err := source.get(ctx, "/edge/v1/change-log/segments/"+strconv.FormatUint(descriptor.First, 10), maxSegmentBytes)
		cancel()
		if err != nil {
			return err
		}
		segment, err := c.verifySegmentSigned(body.Body)
		if err != nil {
			return c.refuse(source, descriptor.First, err)
		}
		if segment.segmentRange != descriptor {
			return c.refuse(source, descriptor.First, errors.New("it is not the segment the list named"))
		}
		if err := checkChain(f.position, segment.segmentRange); err != nil {
			return c.refuse(source, descriptor.First, err)
		}
		if c.logApplyEnabled() {
			if err := c.applyLogSegment(source, segment); err != nil {
				if isLogRejection(err) {
					c.noteLogRejection(time.Now())
					// The segment is valid and signed; it is this host's records that cannot take it. Another source holds the same bytes.
					return fmt.Errorf("segment %d was not applied: %w", descriptor.First, err)
				}
				return err
			}
		}
		next := chainPosition{Sequence: segment.Last, Digest: segment.Digest}
		if err := atomicJSON(filepath.Join(c.dir, changeLogPositionFile), next); err != nil {
			return err
		}
		f.position = next
	}
	return nil
}

func (c *client) refuse(source relaySource, first uint64, reason error) error {
	f := &c.changeLog
	f.refused++
	f.lastRefusal = reason.Error()
	logger.Error("change log segment refused", "event", "change_log_segment_refused", "edge_id", c.id.EdgeID, "error_code", "change_log_segment_refused",
		"source", source.name(), "first_sequence", first, "error", reason.Error())
	return fmt.Errorf("refused segment %d from %s: %w", first, source.name(), reason)
}
