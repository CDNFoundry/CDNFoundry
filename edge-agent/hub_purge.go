package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"sync"
	"time"
)

// A hub relays the purge log to the hosts of its region. It follows the control plane with a long poll, verifies
// every batch, and keeps the newest ones in bounded memory. A batch is served as it was signed, to any reader whose
// position it covers; a reader the hub cannot serve gets 404 and asks its next source. A hub that has not heard from
// the control plane answers 503, so a host never mistakes a cut hub for a quiet log.
const (
	hubPurgeCacheBytes = 64 << 20
	hubPurgeStaleAfter = 60 * time.Second
	hubPurgeBackoff    = time.Second
)

type heldPurgeBatch struct {
	after, last uint64
	data        json.RawMessage
}

type hubPurgeLog struct {
	mu       sync.Mutex
	batches  []heldPurgeBatch // contiguous, oldest first
	bytes    int
	position uint64
	started  bool
	heard    time.Time
	rotation json.RawMessage
	changed  chan struct{}
}

func newHubPurgeLog() *hubPurgeLog { return &hubPurgeLog{changed: make(chan struct{})} }

// followPurges long polls the control plane for purge batches until the hub stops.
func (h *hub) followPurges(ctx context.Context) {
	failures := 0
	for ctx.Err() == nil {
		err := h.pollPurges(ctx)
		if err != nil {
			h.upstreamErrors.Add(1)
			failures++
			if failures == 1 || failures%60 == 0 {
				logger.Warn("hub could not read the purge log", "event", "hub_purge_log_failed", "edge_id", h.c.id.EdgeID, "error", err.Error())
			}
			if !sleepContext(ctx, min(hubBackoffFirst, hubPurgeBackoff*time.Duration(failures))) {
				return
			}
			continue
		}
		failures = 0
		if !sleepContext(ctx, purgeBatchPause) {
			return
		}
	}
}

func (h *hub) pollPurges(ctx context.Context) error {
	h.purges.mu.Lock()
	position, started := h.purges.position, h.purges.started
	h.purges.mu.Unlock()
	wait := purgeHubWait
	limit := purgeBatchLimit
	if !started {
		// A hub that starts has no use for history: it asks only where the log ends.
		wait, limit = 0, 1
	}
	request, cancel := context.WithTimeout(ctx, relayLongPollTimeout)
	defer cancel()
	response, err := h.upstream.get(request, purgeLogPath(position, wait, limit), maxPurgeBatchBytes)
	if err != nil {
		return err
	}
	if response.Status == http.StatusNotModified {
		h.purges.heardNow(true)
		return nil
	}
	var decoded purgeResponse
	var batch purgeBatch
	if json.Unmarshal(response.Body, &decoded) != nil || json.Unmarshal(decoded.Data, &batch) != nil {
		return errors.New("purge log response is not valid JSON")
	}
	var rotation json.RawMessage
	if decoded.KeyRotation != nil {
		if err := h.endorse(decoded.KeyRotation.PublicKey, decoded.KeyRotation.Endorsement); err != nil {
			logger.Warn("hub refused a signing key endorsement", "event", "hub_key_endorsement_refused", "edge_id", h.c.id.EdgeID, "error", err.Error())
		} else {
			rotation, _ = json.Marshal(decoded.KeyRotation)
		}
	}
	h.verifyMu.Lock()
	keys := h.c.trustedSigningKeys()
	_, err = verifyPurgeBatch(batch, keys)
	h.verifyMu.Unlock()
	if err == nil && batch.After != position {
		err = errors.New("the batch does not start at the position asked for")
	}
	if err != nil {
		h.refused.Add(1)
		return err
	}
	if !started {
		h.purges.mu.Lock()
		h.purges.position, h.purges.started = max(batch.Head, batch.Last), true
		h.purges.mu.Unlock()
		return nil
	}
	h.purges.add(heldPurgeBatch{after: batch.After, last: batch.Last, data: decoded.Data}, rotation)
	return nil
}

// heardNow records an answer from the control plane. An empty log starts the hub at its beginning.
func (l *hubPurgeLog) heardNow(starts bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.heard = time.Now()
	l.started = l.started || starts
}

func (l *hubPurgeLog) add(batch heldPurgeBatch, rotation json.RawMessage) {
	l.mu.Lock()
	l.batches = append(l.batches, batch)
	l.bytes += len(batch.data)
	for l.bytes > hubPurgeCacheBytes && len(l.batches) > 1 {
		l.bytes -= len(l.batches[0].data)
		l.batches = l.batches[1:]
	}
	l.position, l.heard = batch.last, time.Now()
	if rotation != nil {
		l.rotation = rotation
	}
	old := l.changed
	l.changed = make(chan struct{})
	l.mu.Unlock()
	close(old)
}

// after returns the held batch that continues a reader's position. current is true when the reader has everything
// the hub has; held is false when the hub cannot say what follows.
func (l *hubPurgeLog) after(position uint64, now time.Time) (data, rotation json.RawMessage, current, held, fresh bool, changed <-chan struct{}) {
	l.mu.Lock()
	defer l.mu.Unlock()
	fresh = l.started && now.Sub(l.heard) < hubPurgeStaleAfter
	if position == l.position {
		return nil, nil, true, true, fresh, l.changed
	}
	for _, batch := range l.batches {
		if batch.after <= position && position < batch.last {
			return batch.data, l.rotation, false, true, fresh, l.changed
		}
	}
	return nil, nil, false, false, fresh, l.changed
}

func (h *hub) servePurges(w http.ResponseWriter, r *http.Request) {
	position := queryUint(r, "after", 0)
	wait := queryBounded(r, "wait", 0, purgeHubWait)
	data, rotation, current, held, fresh, changed := h.purges.after(position, time.Now())
	if fresh && current && wait > 0 {
		if h.waiters.Add(1) > hubMaxWaiters {
			h.waiters.Add(-1)
			http.Error(w, "too many waiting readers", http.StatusServiceUnavailable)
			return
		}
		timer := time.NewTimer(time.Duration(wait) * time.Second)
		select {
		case <-changed:
		case <-timer.C:
		case <-r.Context().Done():
		}
		timer.Stop()
		h.waiters.Add(-1)
		data, rotation, current, held, fresh, _ = h.purges.after(position, time.Now())
	}
	switch {
	case !fresh:
		http.Error(w, "the hub has not heard from the control region", http.StatusServiceUnavailable)
	case !held:
		http.NotFound(w, r)
	case current:
		w.WriteHeader(http.StatusNotModified)
	default:
		if rotation == nil {
			rotation = json.RawMessage("null")
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"data": data, "key_rotation": rotation})
	}
}
