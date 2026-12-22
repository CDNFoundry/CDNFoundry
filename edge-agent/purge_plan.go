package main

import (
	"crypto/md5" // #nosec G501 -- a lookup key that matches ngx.md5 in the cell, not a security boundary.
	"encoding/binary"
	"sync"
)

// Purge markers live in the runtime store beside what the cells serve, so a marker is never evicted and survives a
// cell restart. The layout, which docker/openresty/runtime_store.lua mirrors, is:
//
//	purge_urls    md5(cache key)  -> sequence (8 bytes), purged at (8 bytes)
//	purge_epochs  domain          -> cache epoch (8 bytes), purged at (8 bytes)
//	meta          "purge_state"   -> ready (1 byte), applied sequence (8 bytes), floor (8 bytes)
//
// A cell puts max(marker, floor) into the cache key it looks up, so a purged object is never found again. All
// numbers are big endian. The state is written in the same transaction as the markers, so a lost or replaced store
// reads the log again from the start.
const (
	purgeURLDatabase   = "purge_urls"
	purgeEpochDatabase = "purge_epochs"
	purgeStateKey      = "purge_state"
	purgeCountKey      = "purge_count"
	// A marker outlives the longest cache lifetime (31,536,000 s) and the longest stale window (86,400 s).
	purgeMarkerLifetime = int64(31536000 + 2*86400)
	// At this many URL markers the oldest quarter is replaced by a floor: every object cached before it is stale.
	defaultPurgeMarkerLimit = 4_000_000
	purgePruneChunk         = 20000
)

// storeWrites serializes the writers of the runtime store inside this process: LMDB does not allow one process to
// open an environment twice at once, and activation and the purge log write from different goroutines.
var storeWrites sync.Mutex

type purgeState struct {
	Ready    bool
	Sequence uint64
	Floor    uint64
}

type purgeMark struct {
	Sequence uint64
	At       int64
}

// purgeUpdate is one write transaction of the purge log. Nil fields leave what the store holds.
type purgeUpdate struct {
	URLs     map[string]purgeMark // key: md5 of the cache key
	Epochs   map[string]purgeMark // key: domain; Sequence holds the cache epoch
	Sequence uint64               // the applied position; it never moves backwards
	Floor    uint64               // it never moves backwards
	Ready    *bool
}

func purgeKeyHash(cacheKey string) string {
	sum := md5.Sum([]byte(cacheKey)) // #nosec G401
	return string(sum[:])
}

func encodePurgeMark(mark purgeMark) []byte {
	value := make([]byte, 16)
	binary.BigEndian.PutUint64(value, mark.Sequence)
	binary.BigEndian.PutUint64(value[8:], uint64(mark.At)) // #nosec G115 -- a Unix time.
	return value
}

func decodePurgeMark(value []byte) (purgeMark, bool) {
	if len(value) != 16 {
		return purgeMark{}, false
	}
	return purgeMark{Sequence: binary.BigEndian.Uint64(value), At: int64(binary.BigEndian.Uint64(value[8:]))}, true // #nosec G115
}

func encodePurgeState(state purgeState) []byte {
	value := make([]byte, 17)
	if state.Ready {
		value[0] = 1
	}
	binary.BigEndian.PutUint64(value[1:], state.Sequence)
	binary.BigEndian.PutUint64(value[9:], state.Floor)
	return value
}

func decodePurgeState(value []byte) (purgeState, bool) {
	if len(value) != 17 {
		return purgeState{}, false
	}
	return purgeState{Ready: value[0] == 1, Sequence: binary.BigEndian.Uint64(value[1:]), Floor: binary.BigEndian.Uint64(value[9:])}, true
}
