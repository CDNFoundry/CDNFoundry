package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"path/filepath"
	"strconv"
	"time"
)

// A full snapshot lists every live object of the log at the end of one segment. The platform signs the list once;
// its parts are ordinary objects named by digest, so a hub relays them like any other. A reader that is new, or
// that fell so far behind that the segments it needs are gone, starts from the snapshot and reads only what came
// after it. A snapshot that cannot be verified or loaded changes nothing, and the reader carries on as before.

const (
	snapshotPath      = "/edge/v1/change-log/snapshot"
	snapshotSignature = "change-log-snapshot|"
	maxSnapshotParts  = 4096
	// A reader this many sequence numbers behind the head takes a newer snapshot instead of every segment.
	snapshotBehind = 100000
)

type snapshotPart struct {
	Digest  string `json:"digest"`
	Entries int    `json:"entries"`
}

type snapshotDocument struct {
	Version       int            `json:"version"`
	Sequence      uint64         `json:"sequence"`
	SegmentDigest string         `json:"segment_digest"`
	Entries       int            `json:"entries"`
	Parts         []snapshotPart `json:"parts"`
}

type verifiedSnapshot struct {
	snapshotDocument
	Digest string
}

// position is where a reader of the log stands once it holds the snapshot.
func (s verifiedSnapshot) position() chainPosition {
	return chainPosition{Sequence: s.Sequence, Digest: s.SegmentDigest}
}

// parseSnapshot checks a signed snapshot list against one of the trusted public keys.
func parseSnapshot(raw []byte, keys []string) (verifiedSnapshot, error) {
	var envelope segmentEnvelope
	var none verifiedSnapshot
	if len(raw) == 0 || len(raw) > maxListBytes || json.Unmarshal(raw, &envelope) != nil || !hexDigest.MatchString(envelope.Digest) {
		return none, errors.New("snapshot is not a bounded signed document")
	}
	sum := sha256.Sum256(envelope.Document)
	if hex.EncodeToString(sum[:]) != envelope.Digest {
		return none, errors.New("snapshot digest does not match its document")
	}
	var document snapshotDocument
	decoder := json.NewDecoder(bytes.NewReader(envelope.Document))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&document); err != nil {
		return none, errors.New("snapshot document is malformed: " + err.Error())
	}
	if document.Version != 1 || document.Sequence == 0 || !hexDigest.MatchString(document.SegmentDigest) || len(document.Parts) > maxSnapshotParts {
		return none, errors.New("snapshot header is invalid")
	}
	total := 0
	for _, part := range document.Parts {
		if !hexDigest.MatchString(part.Digest) || part.Entries < 1 {
			return none, errors.New("snapshot names a malformed part")
		}
		total += part.Entries
	}
	if total != document.Entries {
		return none, errors.New("snapshot parts do not hold the entries it names")
	}
	signature, err := hex.DecodeString(envelope.Signature)
	if err != nil || len(signature) != ed25519.SignatureSize {
		return none, errors.New("snapshot signature is malformed")
	}
	message := []byte(snapshotSignature + envelope.Digest + "|" + strconv.FormatUint(document.Sequence, 10) + "|" + document.SegmentDigest)
	for _, key := range keys {
		public, err := hex.DecodeString(key)
		if err == nil && len(public) == ed25519.PublicKeySize && ed25519.Verify(public, message, signature) {
			return verifiedSnapshot{snapshotDocument: document, Digest: envelope.Digest}, nil
		}
	}
	return none, errors.New("snapshot signature mismatch")
}

// parseSnapshotPart decodes the entries of one part, which already matched its digest.
func parseSnapshotPart(body []byte, sequence uint64) ([]segmentEntry, error) {
	var part struct {
		Version int                  `json:"version"`
		Entries [][4]json.RawMessage `json:"entries"`
	}
	if err := json.Unmarshal(body, &part); err != nil || part.Version != 1 {
		return nil, errors.New("snapshot part is malformed")
	}
	entries := make([]segmentEntry, len(part.Entries))
	for index, fields := range part.Entries {
		entry := &entries[index]
		var digest string
		if json.Unmarshal(fields[0], &entry.Sequence) != nil || json.Unmarshal(fields[1], &entry.Kind) != nil ||
			json.Unmarshal(fields[2], &entry.Key) != nil || json.Unmarshal(fields[3], &digest) != nil {
			return nil, errors.New("snapshot part has a malformed entry")
		}
		if entry.Sequence == 0 || entry.Sequence > sequence || entry.Kind == "" || entry.Key == "" || len(entry.Kind) > 32 || len(entry.Key) > 255 || !hexDigest.MatchString(digest) {
			return nil, errors.New("snapshot part has an invalid entry")
		}
		entry.Digest = &digest
	}
	return entries, nil
}

// trySnapshot moves the reader to the newest snapshot of a source, when there is one ahead of it. It reports
// whether the position moved. Nothing changes otherwise: a missing, refused or unloadable snapshot leaves the
// reader where it was, and is not asked for again for a while.
func (c *client) trySnapshot(source relaySource, timeout time.Duration) bool {
	f := &c.changeLog
	if time.Now().Before(f.snapshotRetryAt) {
		return false
	}
	ctx, cancel := c.requestContext(timeout)
	response, err := source.get(ctx, snapshotPath, maxListBytes)
	cancel()
	var status *httpStatusError
	if errors.As(err, &status) && status.Code == http.StatusNotFound {
		f.snapshotRetryAt = time.Now().Add(hubBackoffFirst)
		return false
	}
	var snapshot verifiedSnapshot
	if err == nil {
		snapshot, err = parseSnapshot(response.Body, c.trustedSigningKeys())
	}
	if err == nil && snapshot.Sequence <= f.position.Sequence {
		f.snapshotRetryAt = time.Now().Add(hubBackoffFirst)
		return false
	}
	if err == nil && c.logApplyEnabled() {
		err = c.loadLogSnapshot(source, snapshot)
	}
	if err == nil {
		err = atomicJSON(filepath.Join(c.dir, changeLogPositionFile), snapshot.position())
	}
	if err != nil {
		f.snapshotFailures++
		f.snapshotRetryAt = time.Now().Add(min(hubBackoffMaximum, hubBackoffFirst<<min(f.snapshotFailures-1, 4)))
		logger.Error("change log snapshot not loaded; the agent keeps what it has and reads segments", "event", "change_log_snapshot_refused", "edge_id", c.id.EdgeID,
			"error_code", "change_log_snapshot_refused", "source", source.name(), "error", err.Error())
		return false
	}
	f.snapshotFailures, f.position = 0, snapshot.position()
	logger.Info("change log snapshot loaded", "event", "change_log_snapshot_loaded", "edge_id", c.id.EdgeID, "source", source.name(),
		"sequence", snapshot.Sequence, "entries", snapshot.Entries)
	return true
}

// fetchSnapshotPart reads one part and checks it against its digest.
func (c *client) fetchSnapshotPart(source relaySource, part snapshotPart) ([]byte, error) {
	ctx, cancel := c.requestContext(relayRequestTimeout * 2)
	defer cancel()
	response, err := source.get(ctx, "/edge/v1/change-log/objects/"+part.Digest, maxObjectBytes)
	if err != nil {
		return nil, fmt.Errorf("snapshot part %s: %w", part.Digest[:12], err)
	}
	return response.Body, verifyObject(part.Digest, response.Body)
}
