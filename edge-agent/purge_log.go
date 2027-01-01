package main

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// With EDGE_PURGE_MARKERS on, the agent reads the signed purge log from its first hub, then its second, then the
// control plane, and writes each batch into the runtime store in one transaction. A batch that fails verification
// changes nothing.

const (
	maxPurgeBatchBytes = 8 << 20
	maxPurgeEntries    = 5000
	maxPurgeKeysEntry  = 1000
	purgeBatchLimit    = 1000
	purgeHubWait       = 20
	// How long to leave between reads: after a batch, so purges arriving together travel together; after nothing new
	// from the control plane, which is not long polled so that a fleet does not hold its request workers.
	purgeBatchPause   = 100 * time.Millisecond
	purgeControlPause = 500 * time.Millisecond
	purgeReportEvery  = time.Second
	purgePruneEvery   = 10 * time.Second
)

type purgeEntry struct {
	Sequence uint64   `json:"sequence"`
	Domain   string   `json:"domain"`
	Type     string   `json:"type"`
	Epoch    uint64   `json:"cache_epoch"`
	Keys     []string `json:"cache_keys"`
	At       int64    `json:"at"`
}

type purgeBatch struct {
	EntriesJSON string `json:"entries_json"`
	After       uint64 `json:"after"`
	First       uint64 `json:"first"`
	Last        uint64 `json:"last"`
	Count       int    `json:"count"`
	Floor       uint64 `json:"floor"`
	Digest      string `json:"digest"`
	Signature   string `json:"signature"`
	Head        uint64 `json:"head"`
}

type purgeResponse struct {
	Data        json.RawMessage `json:"data"`
	KeyRotation *struct {
		PublicKey   string `json:"public_key"`
		Endorsement string `json:"endorsement"`
	} `json:"key_rotation"`
}

func purgeLogPath(after uint64, wait, limit int) string {
	return "/edge/v1/purge-log?after=" + strconv.FormatUint(after, 10) + "&wait=" + strconv.Itoa(wait) + "&limit=" + strconv.Itoa(limit)
}

// verifyPurgeBatch checks that a batch is what the platform signed and is internally consistent: it covers every
// purge after `after` up to `last`, so a reader at or beyond `after` misses nothing by applying it.
func verifyPurgeBatch(batch purgeBatch, keys []string) ([]purgeEntry, error) {
	sum := sha256.Sum256([]byte(batch.EntriesJSON))
	if hex.EncodeToString(sum[:]) != batch.Digest {
		return nil, errors.New("purge batch digest does not match its entries")
	}
	signature, err := hex.DecodeString(batch.Signature)
	if err != nil || len(signature) != ed25519.SignatureSize {
		return nil, errors.New("purge batch signature is malformed")
	}
	message := []byte(fmt.Sprintf("purge-log|%d|%d|%d|%d|%d|%s", batch.After, batch.First, batch.Last, batch.Count, batch.Floor, batch.Digest))
	signed := slices.ContainsFunc(keys, func(candidate string) bool {
		key, err := hex.DecodeString(candidate)
		return err == nil && len(key) == ed25519.PublicKeySize && ed25519.Verify(key, message, signature)
	})
	if !signed {
		return nil, errors.New("purge batch signature mismatch")
	}
	var entries []purgeEntry
	decoder := json.NewDecoder(strings.NewReader(batch.EntriesJSON))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&entries); err != nil {
		return nil, errors.New("purge entries are malformed: " + err.Error())
	}
	if len(entries) != batch.Count || len(entries) > maxPurgeEntries {
		return nil, errors.New("purge entry count is out of bounds")
	}
	if len(entries) == 0 {
		if batch.Floor <= batch.After || batch.Last != batch.Floor {
			return nil, errors.New("purge batch holds nothing")
		}
		return entries, nil
	}
	if entries[0].Sequence != batch.First || entries[len(entries)-1].Sequence != batch.Last {
		return nil, errors.New("purge entries do not span the batch")
	}
	previous := batch.After
	for _, entry := range entries {
		if entry.Sequence <= previous {
			return nil, errors.New("purge entries are out of order")
		}
		previous = entry.Sequence
		if entry.Domain == "" || len(entry.Domain) > 253 || entry.Epoch == 0 || len(entry.Keys) > maxPurgeKeysEntry ||
			(entry.Type != "all" && entry.Type != "urls") || (entry.Type == "all") != (len(entry.Keys) == 0) {
			return nil, errors.New("purge entry is invalid")
		}
		for _, key := range entry.Keys {
			if key == "" || len(key) > 4096 {
				return nil, errors.New("purge cache key is out of bounds")
			}
		}
	}
	return entries, nil
}

// purgeUpdateFor turns the entries past the applied position into one store write.
func purgeUpdateFor(position uint64, batch purgeBatch, entries []purgeEntry) purgeUpdate {
	update := purgeUpdate{URLs: map[string]purgeMark{}, Epochs: map[string]purgeMark{}, Sequence: batch.Last}
	if batch.Floor > position {
		update.Floor = batch.Floor
	}
	for _, entry := range entries {
		if entry.Sequence <= position {
			continue
		}
		update.add(entry)
	}
	if batch.Last >= batch.Head {
		ready := true
		update.Ready = &ready
	}
	return update
}

func (u *purgeUpdate) add(entry purgeEntry) {
	if entry.Type == "all" {
		if current := u.Epochs[entry.Domain]; entry.Epoch > current.Sequence {
			u.Epochs[entry.Domain] = purgeMark{entry.Epoch, entry.At}
		}
		return
	}
	for _, key := range entry.Keys {
		hash := purgeKeyHash(key)
		if current := u.URLs[hash]; entry.Sequence > current.Sequence {
			u.URLs[hash] = purgeMark{entry.Sequence, entry.At}
		}
	}
}

type purgeFollower struct {
	directory string
	mapBytes  uint64
	limit     int
	hubs      []hubEndpoint

	// Set by the main loop, which owns the identity, and read by the purge loop.
	mu      sync.Mutex
	sources []relaySource
	control *controlSource
	poster  *client
	keys    []string
	builtOn string

	applied  atomic.Uint64
	reported uint64
	lastPost time.Time
	failures map[string]sourceFailure
	position uint64
	ready    bool
}

// configurePurgeLog turns purge markers on. It needs the runtime store: markers are records the cells read there.
// With it off, a store that holds markers keeps them, and the cells keep honouring them.
func (c *client) configurePurgeLog() error {
	if env("EDGE_PURGE_MARKERS", "false") != "true" {
		if c.storeDir != "" {
			state, known, _, _, err := readPurges(c.storeDir, "", "-")
			if err == nil && known && !state.Ready {
				ready := true
				_, err = writePurges(c.storeDir, c.storeMapBytes, purgeUpdate{Ready: &ready}, 0)
			}
			return err
		}
		return nil
	}
	if c.storeDir == "" {
		return errors.New("EDGE_PURGE_MARKERS needs EDGE_RUNTIME_STORE=true")
	}
	hubs, err := parseHubs(env("EDGE_HUBS", ""))
	if err != nil {
		return err
	}
	follower := &purgeFollower{directory: c.storeDir, mapBytes: c.storeMapBytes, limit: defaultPurgeMarkerLimit, hubs: hubs, failures: map[string]sourceFailure{}}
	if len(hubs) > 0 {
		if _, err := c.identityRoots(required("EDGE_IDENTITY_CA_CERTIFICATE")); err != nil {
			return err
		}
	}
	if err := c.seedPurges(follower); err != nil {
		return err
	}
	c.purges = follower
	return nil
}

// seedPurges opens the purge state. A store that has none starts not ready, so the cells cache nothing from it until
// the log has been read, and takes over the purges this agent kept for the task path.
func (c *client) seedPurges(follower *purgeFollower) error {
	state, known, _, _, err := readPurges(follower.directory, "", "-")
	if err != nil || !known {
		records, loadErr := c.loadPurges()
		if loadErr != nil {
			return loadErr
		}
		ready := false
		update := purgeUpdate{URLs: map[string]purgeMark{}, Epochs: map[string]purgeMark{}, Ready: &ready}
		for _, record := range records {
			update.add(purgeEntry{Sequence: record.PurgeID, Domain: record.Domain, Type: record.Type, Epoch: record.Epoch, Keys: record.Keys, At: record.At})
		}
		if state, err = writePurges(follower.directory, follower.mapBytes, update, follower.limit); err != nil {
			return err
		}
	}
	follower.position, follower.ready = state.Sequence, state.Ready
	follower.applied.Store(state.Sequence)
	return nil
}

// refreshPurgeSources gives the purge loop the current identity, control addresses and signing keys. The main loop
// calls it, because it owns all three.
func (c *client) refreshPurgeSources() {
	f := c.purges
	if f == nil {
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.keys = slices.Clone(c.trustedSigningKeys())
	sum := sha256.Sum256([]byte(c.id.Certificate + "|" + c.controlRoute.Checksum + "|" + c.identityAuthoritiesChecksum()))
	built := hex.EncodeToString(sum[:])
	if f.builtOn == built {
		return
	}
	var sources []relaySource
	if len(f.hubs) > 0 {
		certificate, err := tls.X509KeyPair([]byte(c.id.Certificate), []byte(c.id.PrivateKey))
		roots, caErr := c.identityRoots(env("EDGE_IDENTITY_CA_CERTIFICATE", ""))
		if err != nil || caErr != nil {
			logger.Warn("purge log hubs could not be prepared", "event", "purge_log_failed", "edge_id", c.id.EdgeID, "error", errors.Join(err, caErr).Error())
		} else {
			for _, hub := range f.hubs {
				sources = append(sources, &hubSource{ID: hub.ID, URL: hub.URL, client: hubClientFor(hub, certificate, roots)})
			}
		}
	}
	// Two clients of their own: one reads, one reports, and neither shares mutable routing state with the main loop.
	f.control = newControlSource(c)
	f.poster = newControlSource(c).c
	f.sources, f.builtOn = sources, built
}

func (f *purgeFollower) run(ctx context.Context, edgeID string) {
	cursor, lastPrune := "", time.Time{}
	for ctx.Err() == nil {
		pause := f.step(ctx, edgeID, time.Now())
		f.report(edgeID)
		if time.Since(lastPrune) >= purgePruneEvery {
			next, removed, err := prunePurges(f.directory, f.mapBytes, cursor, time.Now().Unix(), purgePruneChunk)
			if err != nil {
				logger.Warn("purge markers could not be pruned", "event", "purge_log_failed", "edge_id", edgeID, "error", err.Error())
			} else if removed > 0 {
				logger.Info("expired purge markers pruned", "event", "purge_markers_pruned", "edge_id", edgeID, "removed", removed)
			}
			cursor, lastPrune = next, time.Now()
		}
		if !sleepContext(ctx, pause) {
			return
		}
	}
}

var errPurgeNotHeld = errors.New("the source does not hold this part of the purge log")

// step reads from the first source that can answer and returns how long to wait before the next read.
func (f *purgeFollower) step(ctx context.Context, edgeID string, now time.Time) time.Duration {
	f.mu.Lock()
	sources, control := slices.Clone(f.sources), f.control
	f.mu.Unlock()
	if control == nil {
		return purgeControlPause
	}
	for _, source := range append(sources, control) {
		name := source.name()
		if failure, down := f.failures[name]; down && source != control && now.Before(failure.until) {
			continue
		}
		wait := purgeHubWait
		if source == control {
			wait = 0
		}
		started := time.Now()
		applied, err := f.readFrom(ctx, source, wait)
		switch {
		case err == nil:
			delete(f.failures, name)
			if applied {
				return purgeBatchPause
			}
			if source == control {
				return purgeControlPause
			}
			// A hub that answers "nothing new" at once must not be asked again in a tight loop.
			return max(0, purgeControlPause-time.Since(started))
		case errors.Is(err, errPurgeNotHeld):
			continue
		case ctx.Err() != nil:
			return 0
		}
		failure := f.failures[name]
		failure.count++
		failure.until = now.Add(min(hubBackoffMaximum, hubBackoffFirst<<min(failure.count-1, 4)))
		f.failures[name] = failure
		if failure.count == 1 || failure.count%50 == 0 {
			logger.Warn("purge log source failed", "event", "purge_log_failed", "edge_id", edgeID, "source", name, "error", err.Error())
		}
	}
	return time.Second
}

func (f *purgeFollower) readFrom(ctx context.Context, source relaySource, wait int) (bool, error) {
	_, direct := source.(*controlSource)
	request, cancel := context.WithTimeout(ctx, time.Duration(wait)*time.Second+relayRequestTimeout)
	defer cancel()
	response, err := source.get(request, purgeLogPath(f.position, wait, purgeBatchLimit), maxPurgeBatchBytes)
	if err != nil {
		var status *httpStatusError
		if errors.As(err, &status) && status.Code == http.StatusNotFound {
			// A control plane without the route has no log, so nothing is missing; a hub may simply not hold it.
			if direct {
				return false, f.markReady()
			}
			return false, errPurgeNotHeld
		}
		return false, err
	}
	if response.Status == http.StatusNotModified {
		return false, f.markReady()
	}
	return f.apply(response.Body)
}

// apply verifies one response and writes it. Anything wrong with it leaves the store as it was.
func (f *purgeFollower) apply(body []byte) (bool, error) {
	var response purgeResponse
	var batch purgeBatch
	if json.Unmarshal(body, &response) != nil || json.Unmarshal(response.Data, &batch) != nil {
		return false, errors.New("purge log response is not valid JSON")
	}
	f.mu.Lock()
	keys := slices.Clone(f.keys)
	f.mu.Unlock()
	if rotation := response.KeyRotation; rotation != nil && endorsedBy(keys, rotation.PublicKey, rotation.Endorsement) == nil {
		keys = append(keys, rotation.PublicKey)
	}
	entries, err := verifyPurgeBatch(batch, keys)
	if err != nil {
		return false, err
	}
	if batch.After > f.position {
		return false, errors.New("purge batch starts after the applied position")
	}
	if batch.Last <= f.position {
		return false, errPurgeNotHeld
	}
	state, err := writePurges(f.directory, f.mapBytes, purgeUpdateFor(f.position, batch, entries), f.limit)
	if err != nil {
		return false, err
	}
	f.position, f.ready = state.Sequence, state.Ready
	f.applied.Store(state.Sequence)
	return true, nil
}

func (f *purgeFollower) markReady() error {
	if f.ready {
		return nil
	}
	ready := true
	state, err := writePurges(f.directory, f.mapBytes, purgeUpdate{Ready: &ready}, f.limit)
	if err == nil {
		f.ready = state.Ready
	}
	return err
}

// report tells the control plane how far the store has applied the log, at most once a second. The heartbeat
// carries the same number, so a lost report only delays the purge's status.
func (f *purgeFollower) report(edgeID string) {
	if f.position <= f.reported || time.Since(f.lastPost) < purgeReportEvery {
		return
	}
	f.mu.Lock()
	poster := f.poster
	f.mu.Unlock()
	if poster == nil {
		return
	}
	f.lastPost = time.Now()
	if err := poster.request("POST", "/edge/v1/purge-log/applied", map[string]any{"sequence": f.position}, &map[string]any{}, true); err != nil {
		logger.Warn("applied purge position was not reported", "event", "purge_log_failed", "edge_id", edgeID, "error", err.Error())
		return
	}
	f.reported = f.position
}

// applyPurgeTask writes a purge that arrived as a task, so the store stays the one record of what is purged.
func (f *purgeFollower) applyPurgeTask(record persistedPurge) error {
	update := purgeUpdate{URLs: map[string]purgeMark{}, Epochs: map[string]purgeMark{}}
	update.add(purgeEntry{Sequence: record.PurgeID, Domain: record.Domain, Type: record.Type, Epoch: record.Epoch, Keys: record.Keys, At: record.At})
	_, err := writePurges(f.directory, f.mapBytes, update, f.limit)
	return err
}
