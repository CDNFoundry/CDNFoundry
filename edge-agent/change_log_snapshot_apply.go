//go:build cgo

package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
)

const (
	logStateDirectory = "change-log-state"
	// Entries applied in one transaction while a snapshot loads.
	snapshotBatch = 2000
)

// A snapshot is applied in this order, so that every record is checked against objects that are already held.
func snapshotPhase(kind string) int {
	switch kind {
	case kindCertificate:
		return 1
	case kindDomain:
		return 2
	case kindPlacement:
		return 3
	}
	return 0
}

const snapshotPhases = 4

// recoverLogState puts the applied log back when the agent stopped while a snapshot replaced it, and drops a
// half loaded one.
func recoverLogState(directory string) error {
	old := directory + ".old"
	if _, err := os.Stat(directory); os.IsNotExist(err) {
		if _, err := os.Stat(old); err == nil {
			if err := os.Rename(old, directory); err != nil {
				return err
			}
		}
	}
	if err := os.RemoveAll(directory + ".next"); err != nil {
		return err
	}
	return os.RemoveAll(old)
}

// loadLogSnapshot builds a fresh applied log from a snapshot beside the current one and swaps it in only when it
// is complete. Any failure leaves the current log, and what the cells serve, as it was.
func (c *client) loadLogSnapshot(source relaySource, snapshot verifiedSnapshot) error {
	parts := make([][]byte, len(snapshot.Parts))
	for index, part := range snapshot.Parts {
		body, err := c.fetchSnapshotPart(source, part)
		if err != nil {
			return err
		}
		parts[index] = body
	}
	directory := c.logApply.applier.directory
	next := directory + ".next"
	if err := os.RemoveAll(next); err != nil {
		return err
	}
	applier, err := openLogApplier(next, c.id.EdgeID)
	if err != nil {
		return err
	}
	result, err := c.fillLogSnapshot(applier, source, snapshot, parts)
	applier.close()
	if err != nil {
		_ = os.RemoveAll(next)
		return err
	}
	return c.adoptLogState(directory, result)
}

// fillLogSnapshot writes the entries in bounded transactions, each as a segment of a private chain whose last
// link is the segment the snapshot stands for.
func (c *client) fillLogSnapshot(applier *logApplier, source relaySource, snapshot verifiedSnapshot, parts [][]byte) ([]rejectedEntry, error) {
	state := c.logApply
	fetch := func(digest string) ([]byte, error) { return c.fetchLogObject(source, digest) }
	var rejected []rejectedEntry
	var batch []segmentEntry
	previous := ""
	count := uint64(0)
	apply := func(entries []segmentEntry, last bool) error {
		count++
		digest := sha256.Sum256([]byte(fmt.Sprintf("snapshot-batch|%d|%s", count, snapshot.Digest)))
		segment := verifiedSegment{segmentRange: segmentRange{First: count, Last: count, Digest: hex.EncodeToString(digest[:]), Previous: previous}, Entries: entries}
		if last {
			segment.Last, segment.Digest = snapshot.Sequence, snapshot.SegmentDigest
		}
		result, err := applier.applySegment(segment, state.serves, fetch)
		if err != nil {
			return err
		}
		previous = segment.Digest
		rejected = append(rejected, result.Rejected...)
		return nil
	}
	for phase := range snapshotPhases {
		for _, body := range parts {
			entries, err := parseSnapshotPart(body, snapshot.Sequence)
			if err != nil {
				return nil, err
			}
			for _, entry := range entries {
				if snapshotPhase(entry.Kind) != phase {
					continue
				}
				batch = append(batch, entry)
				if len(batch) == snapshotBatch {
					if err := apply(batch, false); err != nil {
						return nil, err
					}
					batch = nil
				}
			}
		}
		// A later phase reads what this one wrote, so it starts from a committed store.
		if len(batch) > 0 {
			if err := apply(batch, false); err != nil {
				return nil, err
			}
			batch = nil
		}
	}
	// The last link records the position of the segment the snapshot stands for.
	return rejected, apply(nil, true)
}

// adoptLogState swaps the loaded store in for the current one.
func (c *client) adoptLogState(directory string, rejected []rejectedEntry) error {
	current := c.logApply
	current.applier.close()
	old := directory + ".old"
	err := os.RemoveAll(old)
	if err == nil {
		err = os.Rename(directory, old)
	}
	if err == nil {
		if err = os.Rename(directory+".next", directory); err != nil {
			_ = os.Rename(old, directory)
		}
	}
	applier, openErr := openLogApplier(directory, c.id.EdgeID)
	if openErr != nil {
		return openErr
	}
	if err != nil {
		// The previous store is still the one in place.
		applier.sharedGeneration = current.applier.sharedGeneration + 1
		current.applier = applier
		return err
	}
	_ = os.RemoveAll(old)
	applier.sharedGeneration = current.applier.sharedGeneration + 1
	// Everything derived from the replaced store is computed again. What the cells serve is unchanged until the next activation.
	next := newLogApplyState(applier)
	next.assigned, next.served, next.pending, next.activatedSig, next.pendingSignature = current.assigned, current.served, current.pending, current.activatedSig, current.pendingSignature
	next.headSequence, next.headKnown, next.segments, next.now = current.headSequence, current.headKnown, current.segments+1, current.now
	next.rejected, next.dirty = current.rejected+uint64(len(rejected)), true
	for _, entry := range rejected {
		next.lastRejected = fmt.Sprintf("sequence %d, %s %q: %s", entry.Sequence, entry.Kind, entry.Key, entry.Reason)
		logger.Error("change log entry rejected while loading a snapshot", "event", "change_log_entry_rejected", "edge_id", c.id.EdgeID,
			"error_code", "change_log_entry_rejected", "sequence", entry.Sequence, "kind", entry.Kind, "key", entry.Key, "error", entry.Reason)
	}
	c.logApply = next
	return nil
}
