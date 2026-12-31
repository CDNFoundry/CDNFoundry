//go:build cgo

package main

import (
	"encoding/binary"
	"runtime"
	"slices"
)

// writePurges applies one update in one write transaction: either every marker and the new position are visible to
// a cell, or none is.
func writePurges(directory string, mapBytes uint64, update purgeUpdate, limit int) (_ purgeState, err error) {
	storeWrites.Lock()
	defer storeWrites.Unlock()
	defer func() { noteStoreWrite(err) }()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	store, err := openRuntimeStore(directory, mapBytes)
	if err != nil {
		return purgeState{}, err
	}
	defer store.close()
	txn, err := store.begin(true)
	if err != nil {
		return purgeState{}, err
	}
	defer txn.abort()
	if _, err := txn.ensureIdentity(); err != nil {
		return purgeState{}, err
	}
	raw, err := txn.get(storeMetaDatabase, purgeStateKey)
	if err != nil {
		return purgeState{}, err
	}
	state, _ := decodePurgeState(raw)
	rawCount, err := txn.get(storeMetaDatabase, purgeCountKey)
	if err != nil {
		return purgeState{}, err
	}
	var count uint64
	if len(rawCount) == 8 {
		count = binary.BigEndian.Uint64(rawCount)
	}
	for database, marks := range map[string]map[string]purgeMark{purgeURLDatabase: update.URLs, purgeEpochDatabase: update.Epochs} {
		for key, mark := range marks {
			previous, err := txn.get(database, key)
			if err != nil {
				return purgeState{}, err
			}
			current, known := decodePurgeMark(previous)
			if known && current.Sequence >= mark.Sequence {
				continue
			}
			if !known && database == purgeURLDatabase {
				count++
			}
			if err := txn.put(database, key, encodePurgeMark(mark)); err != nil {
				return purgeState{}, err
			}
		}
	}
	state.Sequence = max(state.Sequence, update.Sequence)
	state.Floor = max(state.Floor, update.Floor)
	if update.Ready != nil {
		state.Ready = *update.Ready
	}
	if limit > 0 && count > uint64(limit) {
		if state.Floor, count, err = txn.trimPurges(state.Floor, limit); err != nil {
			return purgeState{}, err
		}
	}
	value := make([]byte, 8)
	binary.BigEndian.PutUint64(value, count)
	if err := txn.put(storeMetaDatabase, purgeCountKey, value); err != nil {
		return purgeState{}, err
	}
	if err := txn.put(storeMetaDatabase, purgeStateKey, encodePurgeState(state)); err != nil {
		return purgeState{}, err
	}
	if err := failRuntimeStore("before_commit"); err != nil {
		return purgeState{}, err
	}
	return state, txn.commit()
}

// trimPurges removes the oldest quarter of the URL markers and raises the floor to the newest of them, so a full
// store costs cache misses and never brings a purged object back.
func (t *storeTransaction) trimPurges(floor uint64, limit int) (uint64, uint64, error) {
	keys, values, err := t.scan(purgeURLDatabase, "", -1)
	if err != nil {
		return floor, 0, err
	}
	sequences := make([]uint64, 0, len(values))
	for _, value := range values {
		mark, _ := decodePurgeMark(value)
		sequences = append(sequences, mark.Sequence)
	}
	slices.Sort(sequences)
	drop := len(sequences) - limit*3/4
	if drop <= 0 {
		return floor, uint64(len(sequences)), nil
	}
	cut := sequences[drop-1]
	remaining := uint64(0)
	for index, value := range values {
		if mark, _ := decodePurgeMark(value); mark.Sequence > cut {
			remaining++
		} else if err := t.delete(purgeURLDatabase, keys[index]); err != nil {
			return floor, 0, err
		}
	}
	return max(floor, cut), remaining, nil
}

// prunePurges removes markers older than the longest cache lifetime from one chunk of the URL markers, starting
// after the given key, and returns where the next chunk starts.
func prunePurges(directory string, mapBytes uint64, after string, now int64, chunk int) (string, int, error) {
	storeWrites.Lock()
	defer storeWrites.Unlock()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	store, err := openRuntimeStore(directory, mapBytes)
	if err != nil {
		return "", 0, err
	}
	defer store.close()
	txn, err := store.begin(true)
	if err != nil {
		return "", 0, err
	}
	defer txn.abort()
	keys, values, err := txn.scan(purgeURLDatabase, after, chunk)
	if err != nil {
		return "", 0, err
	}
	removed := 0
	for index, value := range values {
		if mark, ok := decodePurgeMark(value); ok && mark.At >= now-purgeMarkerLifetime {
			continue
		}
		if err := txn.delete(purgeURLDatabase, keys[index]); err != nil {
			return "", 0, err
		}
		removed++
	}
	next := ""
	if len(keys) == chunk {
		next = keys[len(keys)-1]
	}
	if removed == 0 {
		return next, 0, nil
	}
	rawCount, err := txn.get(storeMetaDatabase, purgeCountKey)
	if err != nil {
		return "", 0, err
	}
	if len(rawCount) == 8 {
		count := binary.BigEndian.Uint64(rawCount)
		binary.BigEndian.PutUint64(rawCount, count-min(count, uint64(removed)))
		if err := txn.put(storeMetaDatabase, purgeCountKey, rawCount); err != nil {
			return "", 0, err
		}
	}
	return next, removed, txn.commit()
}

// readPurges returns the purge state of a store, and the markers of one cache key and domain.
func readPurges(directory, cacheKey, domain string) (purgeState, bool, purgeMark, purgeMark, error) {
	storeWrites.Lock()
	defer storeWrites.Unlock()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	var url, epoch purgeMark
	store, err := openRuntimeStore(directory, 0)
	if err != nil {
		return purgeState{}, false, url, epoch, err
	}
	defer store.close()
	txn, err := store.begin(false)
	if err != nil {
		return purgeState{}, false, url, epoch, err
	}
	defer txn.abort()
	raw, err := txn.get(storeMetaDatabase, purgeStateKey)
	if err != nil {
		return purgeState{}, false, url, epoch, err
	}
	state, known := decodePurgeState(raw)
	value, err := txn.get(purgeURLDatabase, purgeKeyHash(cacheKey))
	if err != nil {
		return state, known, url, epoch, err
	}
	url, _ = decodePurgeMark(value)
	value, err = txn.get(purgeEpochDatabase, domain)
	epoch, _ = decodePurgeMark(value)
	return state, known, url, epoch, err
}
