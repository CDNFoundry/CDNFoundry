//go:build cgo

package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"runtime"
	"strings"
	"time"
)

// The agent holds the log it applied in its own LMDB environment, beside its state, with three databases:
//
//	heads    kind NUL key -> digest      the latest entry of every object the log named
//	objects  kind NUL key -> digest+body the bodies this host needs: shared objects, the domains it serves, and the
//	                                     certificates those domains name
//	meta     "applied"    -> position    the last segment applied: its last sequence and digest
//	         "refused"    -> refusals    the objects whose latest entry this host refused
//
// A segment is applied in one write transaction, after every object it names was fetched and checked against
// its digest and after every record in it passed validation. A segment that fails anywhere leaves the
// environment exactly as it was.

const (
	logHeadsDatabase   = "heads"
	logObjectsDatabase = "objects"
	logMetaDatabase    = "meta"
	logMetaApplied     = "applied"
	logMetaRefused     = "refused"
	logStoreMapBytes   = 8 << 30
	logFetchWorkers    = 8
	// maximumRefusedKept bounds the refusals kept with the applied position. Past it the host only knows that there are more.
	maximumRefusedKept = 1000
)

type logApplier struct {
	store     *runtimeStore
	directory string
	// hostID is this host: of the host locations in the log it needs only its own.
	hostID string
	// sharedGeneration changes whenever a shared object (anything but a domain) changes, so a reader holding
	// derived results knows when they are stale.
	sharedGeneration uint64
}

// logRejection is a segment that is valid and signed but that this host will not apply.
type logRejection struct{ Reason string }

func (r logRejection) Error() string { return r.Reason }

func isLogRejection(err error) bool {
	var rejection logRejection
	return errors.As(err, &rejection)
}

type applyResult struct {
	Entries, Fetched, Tombstones int
	Duration                     time.Duration
	AlreadyApplied               bool
	// Rejected are the entries that failed validation. They are not applied; the object keeps its previous record.
	Rejected []rejectedEntry
}

type rejectedEntry struct {
	Sequence uint64 `json:"sequence"`
	Kind     string `json:"kind"`
	Key      string `json:"key"`
	Reason   string `json:"-"`
}

// refusals are the objects whose latest entry this host refused. They are written with the applied position, so a
// restarted agent still knows them. More is set once there were too many to keep, and stays set.
type refusals struct {
	Entries map[string]rejectedEntry `json:"entries"`
	More    bool                     `json:"more"`
}

func readRefusals(read *storeTransaction) (refusals, error) {
	held := refusals{Entries: map[string]rejectedEntry{}}
	raw, err := read.get(logMetaDatabase, logMetaRefused)
	if err != nil || raw == nil {
		return held, err
	}
	if err := json.Unmarshal(raw, &held); err != nil {
		return held, err
	}
	if held.Entries == nil {
		held.Entries = map[string]rejectedEntry{}
	}
	return held, nil
}

// after returns the refusals once a segment is applied: an entry that applied clears the refusal of its object.
func (held refusals) after(segment verifiedSegment, rejected []rejectedEntry) refusals {
	next := refusals{Entries: make(map[string]rejectedEntry, len(held.Entries)), More: held.More}
	for id, entry := range held.Entries {
		next.Entries[id] = entry
	}
	for _, entry := range segment.Entries {
		delete(next.Entries, objectID(entry.Kind, entry.Key))
	}
	for _, entry := range rejected {
		if len(next.Entries) >= maximumRefusedKept {
			next.More = true
			break
		}
		next.Entries[objectID(entry.Kind, entry.Key)] = entry
	}
	return next
}

func openLogApplier(directory, hostID string) (*logApplier, error) {
	store, err := openRuntimeStore(directory, logStoreMapBytes)
	if err != nil {
		return nil, err
	}
	return &logApplier{store: store, directory: directory, hostID: hostID, sharedGeneration: 1}, nil
}

func (a *logApplier) close() { a.store.close() }

func objectID(kind, key string) string { return kind + "\x00" + key }

// position is the end of the log applied so far.
func (a *logApplier) position() chainPosition {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	read, err := a.store.begin(false)
	if err != nil {
		return chainPosition{}
	}
	defer read.abort()
	return readAppliedPosition(read)
}

func readAppliedPosition(read *storeTransaction) chainPosition {
	raw, err := read.get(logMetaDatabase, logMetaApplied)
	var position chainPosition
	if err != nil || raw == nil || json.Unmarshal(raw, &position) != nil || (position.Digest != "" && !hexDigest.MatchString(position.Digest)) {
		return chainPosition{}
	}
	return position
}

// logView is a read-only view of the applied log, with an optional overlay of changes not yet committed.
type logView struct {
	read    *storeTransaction
	heads   map[string]string
	bodies  map[string][]byte
	memo    map[string]heldObject
	missing map[string]bool
}

type heldObject struct {
	digest string
	body   []byte
	ok     bool
}

func (v *logView) resolve(kind, key string) (string, []byte, bool) {
	id := objectID(kind, key)
	if digest, overlaid := v.heads[id]; overlaid {
		if digest == "" {
			return "", nil, false
		}
		if body, ok := v.bodies[id]; ok {
			return digest, body, true
		}
		return "", nil, false
	}
	if held, ok := v.memo[id]; ok {
		return held.digest, held.body, held.ok
	}
	held := v.stored(id)
	v.memo[id] = held
	return held.digest, held.body, held.ok
}

func (v *logView) head(id string) string {
	if digest, overlaid := v.heads[id]; overlaid {
		return digest
	}
	raw, err := v.read.get(logHeadsDatabase, id)
	if err != nil || len(raw) != 64 {
		return ""
	}
	return string(raw)
}

// stored returns the body held for id, only when it is the body of the object's latest entry.
func (v *logView) stored(id string) heldObject {
	raw, err := v.read.get(logObjectsDatabase, id)
	if err != nil || len(raw) <= 64 {
		return heldObject{}
	}
	digest := string(raw[:64])
	if head, err := v.read.get(logHeadsDatabase, id); err != nil || string(head) != digest {
		return heldObject{}
	}
	return heldObject{digest: digest, body: raw[64:], ok: true}
}

// view opens a read-only view. The caller must call done, on the same goroutine, and must not hold the view
// across a call that applies a segment.
func (a *logApplier) view() (*logView, func(), error) {
	runtime.LockOSThread()
	read, err := a.store.begin(false)
	if err != nil {
		runtime.UnlockOSThread()
		return nil, nil, err
	}
	return &logView{read: read, heads: map[string]string{}, bodies: map[string][]byte{}, memo: map[string]heldObject{}},
		func() { read.abort(); runtime.UnlockOSThread() }, nil
}

// missingBodies lists the bodies this host should hold and does not: the domains it serves, and the certificates
// that any held domain names.
func (a *logApplier) missingBodies(assigned func(string) bool, names []string) ([]logWant, error) {
	view, done, err := a.view()
	if err != nil {
		return nil, err
	}
	defer done()
	var wanted []logWant
	seen := map[string]bool{}
	want := func(kind, key string) {
		id := objectID(kind, key)
		if seen[id] {
			return
		}
		seen[id] = true
		if digest := view.head(id); digest != "" && !view.stored(id).ok {
			wanted = append(wanted, logWant{Kind: kind, Key: key, Digest: digest})
		}
	}
	for _, name := range names {
		if !assigned(name) {
			continue
		}
		want(kindDomain, name)
		if _, body, ok := view.resolve(kindDomain, name); ok {
			if references, err := referencedObjects(body); err == nil {
				for _, reference := range references {
					if reference[0] == kindCertificate {
						want(kindCertificate, reference[1])
					}
				}
			}
		}
	}
	return wanted, nil
}

type logWant struct{ Kind, Key, Digest string }

// storeBodies writes bodies that were fetched later than their entry, each only when it is still the head.
func (a *logApplier) storeBodies(items map[logWant][]byte) error {
	if len(items) == 0 {
		return nil
	}
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	txn, err := a.store.begin(true)
	if err != nil {
		return err
	}
	for item, body := range items {
		id := objectID(item.Kind, item.Key)
		head, err := txn.get(logHeadsDatabase, id)
		if err != nil {
			txn.abort()
			return err
		}
		if string(head) != item.Digest {
			continue
		}
		if err := txn.put(logObjectsDatabase, id, append([]byte(item.Digest), body...)); err != nil {
			txn.abort()
			return err
		}
	}
	return txn.commit()
}

// applySegment applies one verified segment. assigned says which domains this host serves; fetch returns the
// body of an object by digest. A segment already applied is a no-op. A segment that does not follow the applied
// position is refused. Any other failure to fetch is an ordinary error, and a record that fails validation is a
// logRejection; both leave the environment untouched.
func (a *logApplier) applySegment(segment verifiedSegment, assigned func(string) bool, fetch func(digest string) ([]byte, error)) (applyResult, error) {
	started := time.Now()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	read, err := a.store.begin(false)
	if err != nil {
		return applyResult{}, err
	}
	position := readAppliedPosition(read)
	if segment.Last <= position.Sequence && position.Digest != "" {
		read.abort()
		return applyResult{AlreadyApplied: true}, nil
	}
	if err := checkChain(position, segment.segmentRange); err != nil {
		read.abort()
		return applyResult{}, logRejection{"segment is out of order: " + err.Error()}
	}
	view := &logView{read: read, heads: map[string]string{}, bodies: map[string][]byte{}, memo: map[string]heldObject{}}
	defer read.abort()
	result := applyResult{Entries: len(segment.Entries)}

	// An entry that fails validation is left out and the object keeps its previous record; the rest of the segment
	// still applies, because one bad record must not freeze every other domain on this host.
	sequences := map[string]uint64{}
	for _, entry := range segment.Entries {
		sequences[objectID(entry.Kind, entry.Key)] = entry.Sequence
	}
	reject := func(id, reason string) {
		kind, key, _ := strings.Cut(id, "\x00")
		result.Rejected = append(result.Rejected, rejectedEntry{Sequence: sequences[id], Kind: kind, Key: key, Reason: reason})
		delete(view.heads, id)
		delete(view.bodies, id)
		delete(view.memo, id)
	}
	var downloads []logWant
	queued := map[string]bool{}
	queue := func(kind, key, digest string) {
		id := objectID(kind, key)
		if queued[id+digest] {
			return
		}
		queued[id+digest] = true
		downloads = append(downloads, logWant{Kind: kind, Key: key, Digest: digest})
	}
	changedShared := false
	for _, entry := range segment.Entries {
		id := objectID(entry.Kind, entry.Key)
		if !knownLogKind(entry.Kind) {
			// A kind a newer control plane added: this host does not apply it and keeps following the log.
			result.Rejected = append(result.Rejected, rejectedEntry{Sequence: entry.Sequence, Kind: entry.Kind, Key: entry.Key, Reason: "this agent does not know the object kind"})
			continue
		}
		// A domain's own placement changes with the domain, and another host's location never matters here, so neither
		// stales every domain's decision.
		foreignLocation := entry.Kind == kindEdgeLocation && entry.Key != a.hostID
		if entry.Kind != kindDomain && entry.Kind != kindPlacement && !foreignLocation {
			changedShared = true
		}
		if entry.Tombstone {
			view.heads[id] = ""
			delete(view.bodies, id)
			result.Tombstones++
			continue
		}
		view.heads[id] = *entry.Digest
		delete(view.bodies, id)
		switch {
		case entry.Kind == kindDomain:
			if assigned(entry.Key) {
				queue(entry.Kind, entry.Key, *entry.Digest)
			}
		case entry.Kind == kindCertificate:
			// Fetched below when a held domain names it, or when it is already held and now renewed.
			if view.stored(id).ok {
				queue(entry.Kind, entry.Key, *entry.Digest)
			}
		case foreignLocation:
			// Known by its digest only.
		default:
			queue(entry.Kind, entry.Key, *entry.Digest)
		}
	}
	if err := a.download(view, downloads, fetch, &result); err != nil {
		return result, err
	}
	// A domain that this segment adds or changes needs the certificates it names.
	var certificates []logWant
	for id, body := range view.bodies {
		if !strings.HasPrefix(id, kindDomain+"\x00") {
			continue
		}
		references, err := referencedObjects(body)
		if err != nil {
			reject(id, "the domain record is unreadable: "+err.Error())
			continue
		}
		for _, reference := range references {
			if reference[0] != kindCertificate {
				continue
			}
			certificateID := objectID(kindCertificate, reference[1])
			if _, have := view.bodies[certificateID]; have {
				continue
			}
			digest := view.head(certificateID)
			if _, changed := view.heads[certificateID]; digest != "" && (changed || !view.stored(certificateID).ok) {
				certificates = append(certificates, logWant{kindCertificate, reference[1], digest})
			}
		}
	}
	if err := a.download(view, certificates, fetch, &result); err != nil {
		return result, err
	}
	for _, id := range sortedKeys(view.bodies) {
		kind, key, _ := strings.Cut(id, "\x00")
		if kind == kindDomain {
			continue
		}
		if err := validateSharedObject(kind, key, view.bodies[id]); err != nil {
			reject(id, err.Error())
		}
	}
	for _, id := range sortedKeys(view.bodies) {
		kind, key, _ := strings.Cut(id, "\x00")
		if kind != kindDomain {
			continue
		}
		if err := validateDomainRecord(key, view.bodies[id], view); err != nil {
			reject(id, err.Error())
		}
	}

	// A thread holds one transaction at a time, so the read view ends before the write begins.
	read.abort()
	txn, err := a.store.begin(true)
	if err != nil {
		return result, err
	}
	for id, digest := range view.heads {
		if digest == "" {
			if err := firstError(txn.delete(logHeadsDatabase, id), txn.delete(logObjectsDatabase, id)); err != nil {
				txn.abort()
				return result, err
			}
			continue
		}
		if err := txn.put(logHeadsDatabase, id, []byte(digest)); err != nil {
			txn.abort()
			return result, err
		}
		if body, ok := view.bodies[id]; ok {
			err = txn.put(logObjectsDatabase, id, append([]byte(digest), body...))
		} else {
			// An older body must never sit under a newer head.
			err = txn.delete(logObjectsDatabase, id)
		}
		if err != nil {
			txn.abort()
			return result, err
		}
	}
	held, err := readRefusals(txn)
	if err != nil {
		txn.abort()
		return result, err
	}
	refused, _ := json.Marshal(held.after(segment, result.Rejected))
	if err := txn.put(logMetaDatabase, logMetaRefused, refused); err != nil {
		txn.abort()
		return result, err
	}
	next, _ := json.Marshal(chainPosition{Sequence: segment.Last, Digest: segment.Digest})
	if err := txn.put(logMetaDatabase, logMetaApplied, next); err != nil {
		txn.abort()
		return result, err
	}
	if err := failLogApply("commit"); err != nil {
		txn.abort()
		return result, err
	}
	if err := txn.commit(); err != nil {
		return result, err
	}
	if changedShared {
		a.sharedGeneration++
	}
	result.Duration = time.Since(started)
	return result, nil
}

func firstError(errs ...error) error {
	for _, err := range errs {
		if err != nil {
			return err
		}
	}
	return nil
}

// download fetches and checks the wanted objects, a few at a time, into the view's overlay.
func (a *logApplier) download(view *logView, wanted []logWant, fetch func(string) ([]byte, error), result *applyResult) error {
	type outcome struct {
		want logWant
		body []byte
		err  error
	}
	if len(wanted) == 0 {
		return nil
	}
	jobs := make(chan logWant)
	outcomes := make(chan outcome, len(wanted))
	workers := min(logFetchWorkers, len(wanted))
	for range workers {
		go func() {
			for want := range jobs {
				body, err := fetch(want.Digest)
				if err == nil {
					err = verifyObject(want.Digest, body)
				}
				outcomes <- outcome{want, body, err}
			}
		}()
	}
	for _, want := range wanted {
		jobs <- want
	}
	close(jobs)
	var failure error
	for range wanted {
		item := <-outcomes
		if item.err != nil {
			if failure == nil {
				failure = fmt.Errorf("object %s of %s %q: %w", item.want.Digest[:12], item.want.Kind, item.want.Key, item.err)
			}
			continue
		}
		id := objectID(item.want.Kind, item.want.Key)
		if view.heads[id] == item.want.Digest || (view.heads[id] == "" && view.head(id) == item.want.Digest) {
			view.bodies[id] = item.body
			if _, overlaid := view.heads[id]; !overlaid {
				view.heads[id] = item.want.Digest
			}
		}
		result.Fetched++
	}
	return failure
}

func knownLogKind(kind string) bool {
	switch kind {
	case kindDomain, kindPlatformDefaults, kindPool, kindCacheProfile, kindCompressionProfile, kindWAFProfile, kindWAFRuleset, kindCertificate, kindPlacement, kindEdgeLocation:
		return true
	}
	return false
}

// logApplyFault is set only by same-package failure-injection tests.
var logApplyFault func(string) error

func failLogApply(stage string) error {
	if logApplyFault != nil {
		return logApplyFault(stage)
	}
	return nil
}
