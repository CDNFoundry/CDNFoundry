//go:build cgo

package main

/*
#cgo LDFLAGS: -llmdb
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <lmdb.h>

// Go memory never goes into an MDB_val here: the helpers build the values on the C side, so no Go pointer is
// stored in memory C holds.
static int store_put(MDB_txn *txn, MDB_dbi dbi, const void *key, size_t key_length, const void *value, size_t value_length) {
	MDB_val k = {key_length, (void *)key}, v = {value_length, (void *)value};
	return mdb_put(txn, dbi, &k, &v, 0);
}
static int store_del(MDB_txn *txn, MDB_dbi dbi, const void *key, size_t key_length) {
	MDB_val k = {key_length, (void *)key};
	return mdb_del(txn, dbi, &k, NULL);
}
// store_get copies a value into a malloc'd buffer the caller frees, so it outlives the transaction.
static int store_get(MDB_txn *txn, MDB_dbi dbi, const void *key, size_t key_length, void **out, size_t *out_length) {
	MDB_val k = {key_length, (void *)key}, v;
	int rc = mdb_get(txn, dbi, &k, &v);
	if (rc != 0) return rc;
	*out = malloc(v.mv_size ? v.mv_size : 1);
	if (*out == NULL) return ENOMEM;
	memcpy(*out, v.mv_data, v.mv_size);
	*out_length = v.mv_size;
	return 0;
}
static int store_cursor_next(MDB_cursor *cursor, MDB_cursor_op op, void **key, size_t *key_length, void **value, size_t *value_length) {
	MDB_val k, v;
	int rc = mdb_cursor_get(cursor, &k, &v, op);
	if (rc != 0) return rc;
	*key = k.mv_data; *key_length = k.mv_size; *value = v.mv_data; *value_length = v.mv_size;
	return 0;
}
// store_cursor_seek positions on the first key at or after the given one.
static int store_cursor_seek(MDB_cursor *cursor, const void *from, size_t from_length, void **key, size_t *key_length, void **value, size_t *value_length) {
	MDB_val k = {from_length, (void *)from}, v;
	int rc = mdb_cursor_get(cursor, &k, &v, MDB_SET_RANGE);
	if (rc != 0) return rc;
	*key = k.mv_data; *key_length = k.mv_size; *value = v.mv_data; *value_length = v.mv_size;
	return 0;
}
*/
import "C"

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"runtime"
	"unsafe"
)

const storeCgoAvailable = true

// runtimeStore is one open LMDB environment. Only one write transaction runs at a time (LMDB serializes
// writers), and the agent runs one activation at a time.
type runtimeStore struct {
	env *C.MDB_env
}

// lmdbFailure is an LMDB return code with the operation that produced it.
type lmdbFailure struct {
	operation string
	code      int
}

func (f lmdbFailure) Error() string {
	return fmt.Sprintf("%s: %s", f.operation, C.GoString(C.mdb_strerror(C.int(f.code))))
}

func lmdbError(operation string, code C.int) error {
	if code == 0 {
		return nil
	}
	return lmdbFailure{operation, int(code)}
}

func isNotFound(err error) bool {
	var failure lmdbFailure
	return errors.As(err, &failure) && failure.code == C.MDB_NOTFOUND
}

func openRuntimeStore(directory string, mapBytes uint64) (*runtimeStore, error) {
	if mapBytes == 0 {
		mapBytes = storeDefaultMapBytes
	}
	if err := os.MkdirAll(directory, 0770); err != nil {
		return nil, err
	}
	var env *C.MDB_env
	if err := lmdbError("create", C.mdb_env_create(&env)); err != nil {
		return nil, err
	}
	// The databases named above, one index per cell, and room for a few more.
	if err := lmdbError("set maximum databases", C.mdb_env_set_maxdbs(env, C.MDB_dbi(8+maximumStoreCells))); err != nil {
		C.mdb_env_close(env)
		return nil, err
	}
	if err := lmdbError("set map size", C.mdb_env_set_mapsize(env, C.size_t(mapBytes))); err != nil {
		C.mdb_env_close(env)
		return nil, err
	}
	path := C.CString(directory)
	defer C.free(unsafe.Pointer(path))
	// MDB_NORDAHEAD keeps random lookups from reading ahead in a store larger than memory.
	if err := lmdbError("open", C.mdb_env_open(env, path, C.MDB_NORDAHEAD, 0660)); err != nil {
		C.mdb_env_close(env)
		return nil, err
	}
	return &runtimeStore{env: env}, nil
}

func (s *runtimeStore) close() {
	if s.env != nil {
		C.mdb_env_close(s.env)
		s.env = nil
	}
}

type storeTransaction struct {
	txn *C.MDB_txn
	dbi map[string]C.MDB_dbi
}

func (s *runtimeStore) begin(write bool) (*storeTransaction, error) {
	var flags C.uint
	if !write {
		flags = C.MDB_RDONLY
	}
	var txn *C.MDB_txn
	if err := lmdbError("begin", C.mdb_txn_begin(s.env, nil, flags, &txn)); err != nil {
		return nil, err
	}
	return &storeTransaction{txn: txn, dbi: map[string]C.MDB_dbi{}}, nil
}

func (t *storeTransaction) open(name string, create bool) (C.MDB_dbi, error) {
	if dbi, ok := t.dbi[name]; ok {
		return dbi, nil
	}
	var flags C.uint
	if create {
		flags = C.MDB_CREATE
	}
	cname := C.CString(name)
	defer C.free(unsafe.Pointer(cname))
	var dbi C.MDB_dbi
	if err := lmdbError("open database "+name, C.mdb_dbi_open(t.txn, cname, flags, &dbi)); err != nil {
		return 0, err
	}
	t.dbi[name] = dbi
	return dbi, nil
}

func (t *storeTransaction) abort() {
	if t.txn != nil {
		C.mdb_txn_abort(t.txn)
		t.txn = nil
	}
}

func (t *storeTransaction) commit() error {
	txn := t.txn
	t.txn = nil
	return lmdbError("commit", C.mdb_txn_commit(txn))
}

func bytesPointer(value []byte) unsafe.Pointer {
	if len(value) == 0 {
		return unsafe.Pointer(&[]byte{0}[0])
	}
	return unsafe.Pointer(&value[0])
}

func (t *storeTransaction) put(name, key string, value []byte) error {
	dbi, err := t.open(name, true)
	if err != nil {
		return err
	}
	keyBytes := []byte(key)
	return lmdbError("put", C.store_put(t.txn, dbi, bytesPointer(keyBytes), C.size_t(len(keyBytes)), bytesPointer(value), C.size_t(len(value))))
}

func (t *storeTransaction) delete(name, key string) error {
	dbi, err := t.open(name, true)
	if err != nil {
		return err
	}
	keyBytes := []byte(key)
	code := C.store_del(t.txn, dbi, bytesPointer(keyBytes), C.size_t(len(keyBytes)))
	if code == C.MDB_NOTFOUND {
		return nil
	}
	return lmdbError("delete", code)
}

// get returns a copy of the value, or nil when the key or the database does not exist.
func (t *storeTransaction) get(name, key string) ([]byte, error) {
	dbi, err := t.open(name, false)
	if err != nil {
		if isNotFound(err) {
			return nil, nil
		}
		return nil, err
	}
	keyBytes := []byte(key)
	var out unsafe.Pointer
	var length C.size_t
	code := C.store_get(t.txn, dbi, bytesPointer(keyBytes), C.size_t(len(keyBytes)), &out, &length)
	if code == C.MDB_NOTFOUND {
		return nil, nil
	}
	if err := lmdbError("get", code); err != nil {
		return nil, err
	}
	defer C.free(out)
	return C.GoBytes(out, C.int(length)), nil
}

// entries returns every key with the first digest bytes of its value (or the whole value when keepValue).
func (t *storeTransaction) entries(name string, keepValue bool) (map[string][]byte, error) {
	result := map[string][]byte{}
	dbi, err := t.open(name, false)
	if err != nil {
		if isNotFound(err) {
			return result, nil
		}
		return nil, err
	}
	var cursor *C.MDB_cursor
	if err := lmdbError("cursor", C.mdb_cursor_open(t.txn, dbi, &cursor)); err != nil {
		return nil, err
	}
	defer C.mdb_cursor_close(cursor)
	op := C.MDB_cursor_op(C.MDB_FIRST)
	for {
		var key, value unsafe.Pointer
		var keyLength, valueLength C.size_t
		code := C.store_cursor_next(cursor, op, &key, &keyLength, &value, &valueLength)
		if code == C.MDB_NOTFOUND {
			return result, nil
		}
		if err := lmdbError("cursor", code); err != nil {
			return nil, err
		}
		op = C.MDB_cursor_op(C.MDB_NEXT)
		stored := C.GoBytes(value, C.int(valueLength))
		if !keepValue && len(stored) > storeDigestBytes {
			stored = stored[:storeDigestBytes]
		}
		result[string(C.GoBytes(key, C.int(keyLength)))] = stored
	}
}

// scan returns up to limit entries (all when limit is negative) with a key after the given one, in key order.
func (t *storeTransaction) scan(name, after string, limit int) ([]string, [][]byte, error) {
	dbi, err := t.open(name, false)
	if err != nil {
		if isNotFound(err) {
			return nil, nil, nil
		}
		return nil, nil, err
	}
	var cursor *C.MDB_cursor
	if err := lmdbError("cursor", C.mdb_cursor_open(t.txn, dbi, &cursor)); err != nil {
		return nil, nil, err
	}
	defer C.mdb_cursor_close(cursor)
	var keys []string
	var values [][]byte
	var key, value unsafe.Pointer
	var keyLength, valueLength C.size_t
	var code C.int
	if after == "" {
		code = C.store_cursor_next(cursor, C.MDB_cursor_op(C.MDB_FIRST), &key, &keyLength, &value, &valueLength)
	} else {
		from := []byte(after)
		code = C.store_cursor_seek(cursor, bytesPointer(from), C.size_t(len(from)), &key, &keyLength, &value, &valueLength)
	}
	for limit < 0 || len(keys) < limit {
		if code == C.MDB_NOTFOUND {
			break
		}
		if err := lmdbError("cursor", code); err != nil {
			return nil, nil, err
		}
		if found := string(C.GoBytes(key, C.int(keyLength))); found != after {
			keys, values = append(keys, found), append(values, C.GoBytes(value, C.int(valueLength)))
		}
		code = C.store_cursor_next(cursor, C.MDB_cursor_op(C.MDB_NEXT), &key, &keyLength, &value, &valueLength)
	}
	return keys, values, nil
}

// applyRuntimeStore writes the plan in one write transaction. Either every record and every cell meta of the
// plan is visible to a reader afterwards, or none is: a failure aborts the transaction and the previous state
// stays. Records whose digest did not change are not written, so one changed domain touches a few pages.
func applyRuntimeStore(directory string, mapBytes uint64, plan storePlan) (storeID string, changed int, err error) {
	storeWrites.Lock()
	defer storeWrites.Unlock()
	defer func() { noteStoreWrite(err) }()
	// LMDB ties a write transaction to the thread that began it.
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
	storeID, err = txn.ensureIdentity()
	if err != nil {
		return "", 0, err
	}
	if !plan.AllowSequenceRegression {
		for cell, meta := range plan.Meta {
			raw, err := txn.get(storeMetaDatabase, storeMetaCellPrefix+cell)
			if err != nil {
				return "", 0, err
			}
			var current storeCellMeta
			if raw != nil && json.Unmarshal(raw, &current) == nil && current.Sequence > meta.Sequence {
				return "", 0, errors.New("runtime store sequence cannot move backwards")
			}
		}
	}
	for _, shared := range []struct {
		name    string
		desired map[string][]byte
	}{{storeHostsDatabase, plan.Hosts}, {storeCertsDatabase, plan.Certs}, {storeListsDatabase, plan.Lists}} {
		count, err := txn.reconcile(shared.name, shared.desired, storeDigestBytes)
		if err != nil {
			return "", 0, err
		}
		changed += count
	}
	for cell, index := range plan.Index {
		count, err := txn.reconcile(storeIndexPrefix+cell, index, -1)
		if err != nil {
			return "", 0, err
		}
		changed += count
	}
	// A cell that is no longer assigned has its index removed.
	existing, err := txn.entries(storeMetaDatabase, false)
	if err != nil {
		return "", 0, err
	}
	for key := range existing {
		if len(key) > len(storeMetaCellPrefix) && key[:len(storeMetaCellPrefix)] == storeMetaCellPrefix {
			cell := key[len(storeMetaCellPrefix):]
			if _, keep := plan.Meta[cell]; !keep {
				if _, err := txn.reconcile(storeIndexPrefix+cell, map[string][]byte{}, -1); err != nil {
					return "", 0, err
				}
				if err := txn.delete(storeMetaDatabase, key); err != nil {
					return "", 0, err
				}
			}
		}
	}
	for cell, meta := range plan.Meta {
		body, err := json.Marshal(meta)
		if err != nil {
			return "", 0, err
		}
		if err := txn.put(storeMetaDatabase, storeMetaCellPrefix+cell, body); err != nil {
			return "", 0, err
		}
	}
	if err := failRuntimeStore("before_commit"); err != nil {
		return "", 0, err
	}
	if err := txn.commit(); err != nil {
		return "", 0, err
	}
	return storeID, changed, nil
}

// reconcile makes one database hold exactly the desired entries. compare is the number of leading bytes of the
// stored value that identify it (the digest of a record), or -1 to compare whole values.
func (t *storeTransaction) reconcile(name string, desired map[string][]byte, compare int) (int, error) {
	existing, err := t.entries(name, compare < 0)
	if err != nil {
		return 0, err
	}
	changed := 0
	for key, value := range desired {
		if previous, ok := existing[key]; ok {
			want := value
			if compare >= 0 && len(want) > compare {
				want = want[:compare]
			}
			if string(previous) == string(want) {
				continue
			}
		}
		if err := t.put(name, key, value); err != nil {
			return 0, err
		}
		changed++
	}
	for key := range existing {
		if _, ok := desired[key]; !ok {
			if err := t.delete(name, key); err != nil {
				return 0, err
			}
			changed++
		}
	}
	return changed, nil
}

// ensureIdentity returns the random identity of this store, creating it on first use. A cell compares it with
// the identity in its cell file, so a store that was replaced is noticed and reopened.
func (t *storeTransaction) ensureIdentity() (string, error) {
	raw, err := t.get(storeMetaDatabase, storeMetaStoreKey)
	if err != nil {
		return "", err
	}
	var stored struct {
		SchemaVersion int    `json:"schema_version"`
		StoreID       string `json:"store_id"`
	}
	if raw != nil && json.Unmarshal(raw, &stored) == nil && stored.StoreID != "" && stored.SchemaVersion == storeSchemaVersion {
		return stored.StoreID, nil
	}
	random := make([]byte, 8)
	if _, err := rand.Read(random); err != nil {
		return "", err
	}
	stored.SchemaVersion, stored.StoreID = storeSchemaVersion, hex.EncodeToString(random)
	body, _ := json.Marshal(stored)
	if err := t.put(storeMetaDatabase, storeMetaStoreKey, body); err != nil {
		return "", err
	}
	return stored.StoreID, nil
}

// readRuntimeStoreHost returns the verified host record of one cell, for tests and the verification command.
func readRuntimeStoreHost(directory, cell, hostname string) (map[string]any, error) {
	storeWrites.Lock()
	defer storeWrites.Unlock()
	store, err := openRuntimeStore(directory, 0)
	if err != nil {
		return nil, err
	}
	defer store.close()
	txn, err := store.begin(false)
	if err != nil {
		return nil, err
	}
	defer txn.abort()
	digestValue, err := txn.get(storeIndexPrefix+cell, hostname)
	if err != nil || digestValue == nil {
		return nil, err
	}
	record, err := txn.get(storeHostsDatabase, hostname)
	if err != nil || record == nil {
		return nil, err
	}
	body, err := verifyStoreRecord(storeHostsDatabase, hostname, record)
	if err != nil || string(storeRecordDigest(record)) != string(digestValue) {
		return nil, errors.New("host record does not match the cell index")
	}
	var config map[string]any
	return config, json.Unmarshal(body, &config)
}
