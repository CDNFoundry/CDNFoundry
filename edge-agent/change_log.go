package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
)

// The change log is a chain of signed segments. A reader that holds a segment can prove three things from the
// segment alone and the platform public key: the bytes are the ones that were signed, the signature covers the
// range and the segment before it, and nothing was skipped. Hubs and agents run the same checks, so a hub is a
// cache and never a source of truth.

const (
	maxSegmentBytes   = 8 << 20
	maxSegmentEntries = 5000
	segmentSignature  = "change-log-segment|"
)

var hexDigest = regexp.MustCompile(`^[0-9a-f]{64}$`)

type segmentEnvelope struct {
	Digest    string          `json:"digest"`
	Signature string          `json:"signature"`
	Document  json.RawMessage `json:"document"`
}

type segmentEntry struct {
	Sequence       uint64  `json:"sequence"`
	Kind           string  `json:"kind"`
	Key            string  `json:"key"`
	Digest         *string `json:"digest"`
	PreviousDigest *string `json:"previous_digest"`
	Tombstone      bool    `json:"tombstone"`
}

type segmentDocument struct {
	Version        int            `json:"version"`
	FirstSequence  uint64         `json:"first_sequence"`
	LastSequence   uint64         `json:"last_sequence"`
	PreviousDigest *string        `json:"previous_digest"`
	Entries        []segmentEntry `json:"entries"`
}

// segmentRange describes one verified segment without its entries.
type segmentRange struct {
	First    uint64 `json:"first_sequence"`
	Last     uint64 `json:"last_sequence"`
	Digest   string `json:"digest"`
	Previous string `json:"previous_digest"`
}

type verifiedSegment struct {
	segmentRange
	// ObjectDigests are the objects the segment's entries name, once each, in entry order.
	ObjectDigests []string
	// Entries are the segment's entries in order, for a reader that applies them.
	Entries []segmentEntry
}

// segmentMessage is what the platform signs: the document digest, the sequence range, and the previous digest.
func segmentMessage(digest string, first, last uint64, previous string) []byte {
	return []byte(segmentSignature + digest + "|" + strconv.FormatUint(first, 10) + "|" + strconv.FormatUint(last, 10) + "|" + previous)
}

// parseSegment checks everything that does not depend on a key or a neighbour: size, the digest of the signed
// document, and the shape of its entries. It never trusts the envelope's own claims about the document.
func parseSegment(raw []byte) (segmentEnvelope, segmentDocument, error) {
	var envelope segmentEnvelope
	var document segmentDocument
	if len(raw) == 0 || len(raw) > maxSegmentBytes {
		return envelope, document, errors.New("segment size is out of bounds")
	}
	if err := json.Unmarshal(raw, &envelope); err != nil {
		return envelope, document, errors.New("segment is not valid JSON")
	}
	if !hexDigest.MatchString(envelope.Digest) {
		return envelope, document, errors.New("segment digest is malformed")
	}
	sum := sha256.Sum256(envelope.Document)
	if hex.EncodeToString(sum[:]) != envelope.Digest {
		return envelope, document, errors.New("segment digest does not match its document")
	}
	decoder := json.NewDecoder(bytes.NewReader(envelope.Document))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&document); err != nil {
		return envelope, document, errors.New("segment document is malformed: " + err.Error())
	}
	if document.Version != 1 || document.FirstSequence == 0 || document.FirstSequence > document.LastSequence {
		return envelope, document, errors.New("segment range is invalid")
	}
	if document.PreviousDigest != nil && !hexDigest.MatchString(*document.PreviousDigest) {
		return envelope, document, errors.New("segment previous digest is malformed")
	}
	if len(document.Entries) == 0 || len(document.Entries) > maxSegmentEntries {
		return envelope, document, errors.New("segment entry count is out of bounds")
	}
	var last uint64
	for index, entry := range document.Entries {
		if entry.Sequence < document.FirstSequence || entry.Sequence > document.LastSequence || (index > 0 && entry.Sequence <= last) {
			return envelope, document, errors.New("segment entries are out of order or outside the range")
		}
		last = entry.Sequence
		if entry.Tombstone != (entry.Digest == nil) {
			return envelope, document, errors.New("segment entry has an inconsistent tombstone")
		}
		if entry.Digest != nil && !hexDigest.MatchString(*entry.Digest) {
			return envelope, document, errors.New("segment entry digest is malformed")
		}
		if entry.Kind == "" || entry.Key == "" || len(entry.Kind) > 32 || len(entry.Key) > 255 {
			return envelope, document, errors.New("segment entry names no object")
		}
	}
	if document.Entries[0].Sequence != document.FirstSequence || last != document.LastSequence {
		return envelope, document, errors.New("segment entries do not span its range")
	}
	return envelope, document, nil
}

// verifySegmentWith checks the signature against one public key (hex).
func verifySegmentWith(envelope segmentEnvelope, document segmentDocument, publicKey string) error {
	key, err := hex.DecodeString(publicKey)
	if err != nil || len(key) != ed25519.PublicKeySize {
		return errors.New("invalid signing public key")
	}
	signature, err := hex.DecodeString(envelope.Signature)
	if err != nil || len(signature) != ed25519.SignatureSize {
		return errors.New("segment signature is malformed")
	}
	previous := ""
	if document.PreviousDigest != nil {
		previous = *document.PreviousDigest
	}
	if !ed25519.Verify(key, segmentMessage(envelope.Digest, document.FirstSequence, document.LastSequence, previous), signature) {
		return errors.New("segment signature mismatch")
	}
	return nil
}

func summarize(envelope segmentEnvelope, document segmentDocument) verifiedSegment {
	previous := ""
	if document.PreviousDigest != nil {
		previous = *document.PreviousDigest
	}
	summary := verifiedSegment{segmentRange: segmentRange{First: document.FirstSequence, Last: document.LastSequence, Digest: envelope.Digest, Previous: previous}, Entries: document.Entries}
	seen := map[string]bool{}
	for _, entry := range document.Entries {
		if entry.Digest != nil && !seen[*entry.Digest] {
			seen[*entry.Digest] = true
			summary.ObjectDigests = append(summary.ObjectDigests, *entry.Digest)
		}
	}
	return summary
}

// chainPosition is the end of the log a reader has already verified. The zero value means nothing yet.
type chainPosition struct {
	Sequence uint64 `json:"sequence"`
	Digest   string `json:"digest"`
}

// checkChain proves that next directly follows the verified position: it names the position's digest as its
// predecessor, and starts after it. The first segment of a log has no predecessor.
func checkChain(position chainPosition, next segmentRange) error {
	if position.Digest == "" {
		if next.Previous != "" {
			return fmt.Errorf("segment %d names a predecessor this reader does not hold", next.First)
		}
		return nil
	}
	if next.Previous != position.Digest {
		return fmt.Errorf("segment %d does not follow the verified segment: the chain is broken", next.First)
	}
	if next.First <= position.Sequence {
		return fmt.Errorf("segment %d overlaps the verified sequence %d", next.First, position.Sequence)
	}
	return nil
}

// verifyObject checks that an object body is the one its digest names.
func verifyObject(digest string, body []byte) error {
	if !hexDigest.MatchString(digest) {
		return errors.New("object digest is malformed")
	}
	sum := sha256.Sum256(body)
	if hex.EncodeToString(sum[:]) != digest {
		return errors.New("object does not match its digest")
	}
	return nil
}

// verifySegmentSigned parses a segment and verifies its signature against every trusted key. A segment signed by
// a key that a trusted key endorsed during a rotation proves that key, exactly as for an artifact.
func (c *client) verifySegmentSigned(raw []byte) (verifiedSegment, error) {
	envelope, document, err := parseSegment(raw)
	if err != nil {
		return verifiedSegment{}, err
	}
	var failure error
	for _, key := range c.trustedSigningKeys() {
		if err := verifySegmentWith(envelope, document, key); err != nil {
			if failure == nil {
				failure = err
			}
			continue
		}
		if key != c.id.PublicKey {
			c.id.PublicKey, c.id.AcceptedPublicKeys = key, nil
			if err := c.persistIdentity(); err != nil {
				return verifiedSegment{}, err
			}
			logger.Info("new signing key proven by a change log segment; the previous key is retired", "event", "signing_key_rotated", "edge_id", c.id.EdgeID)
		}
		return summarize(envelope, document), nil
	}
	return verifiedSegment{}, failure
}
