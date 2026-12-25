package main

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
)

// The runtime store holds what every cell needs to serve its hostnames, in one memory-mapped environment
// per edge host that OpenResty cells read on demand (docker/openresty/runtime_store.lua). The layout, which
// the Lua reader mirrors, is:
//
//	hosts    hostname      -> record   compiled host configuration, shared by every cell that serves it
//	certs    certificate id -> record  certificate, chain and private key
//	lists    domain id     -> record   the IP lists of a domain
//	index:C  hostname      -> digest   the hostnames cell C serves, with the digest of their host record
//	meta     "store"       -> store identity; "cell:C" -> what cell C should be serving
//
// A record is a 16 byte digest of its kind, key and body, then the JSON body. The digest binds the body to
// its key, so a value moved to another key, a torn page or a flipped bit is refused rather than served.
const (
	storeSchemaVersion   = 1
	storeDigestBytes     = 16
	maximumStoreRecord   = 1 << 20
	maximumStoreCells    = 32
	storeHostsDatabase   = "hosts"
	storeCertsDatabase   = "certs"
	storeListsDatabase   = "lists"
	storeMetaDatabase    = "meta"
	storeIndexPrefix     = "index:"
	storeMetaStoreKey    = "store"
	storeMetaCellPrefix  = "cell:"
	storeDefaultMapBytes = 64 << 30
)

// storeCell is one cell's share of an activation: what it serves and the identity the cell file will carry.
type storeCell struct {
	Name     string
	Identity string
	// Sequence is the sequence at which the content of the cell last changed.
	Sequence uint64
	Runtime  map[string]any
}

// storeCellMeta is written to the meta database for each cell in the same transaction as its records.
type storeCellMeta struct {
	SchemaVersion   int               `json:"schema_version"`
	Identity        string            `json:"identity"`
	Sequence        uint64            `json:"sequence"`
	HostCount       int               `json:"host_count"`
	DatasetVersions map[string]string `json:"dataset_versions,omitempty"`
}

// storePlan is the complete desired content of the store, validated before anything is written.
type storePlan struct {
	Hosts map[string][]byte
	Certs map[string][]byte
	Lists map[string][]byte
	Index map[string]map[string][]byte
	Meta  map[string]storeCellMeta
	// AllowSequenceRegression is for the build tool only; an agent never moves a cell backwards.
	AllowSequenceRegression bool
}

func storeRecord(kind, key string, body []byte) []byte {
	sum := sha256.Sum256(append([]byte(kind+"\x00"+key+"\x00"), body...))
	return append(append(make([]byte, 0, storeDigestBytes+len(body)), sum[:storeDigestBytes]...), body...)
}

// storeRecordDigest returns the digest header of a stored record.
func storeRecordDigest(record []byte) []byte { return record[:storeDigestBytes] }

// verifyStoreRecord returns the body of a record when its digest matches its kind and key.
func verifyStoreRecord(kind, key string, record []byte) ([]byte, error) {
	if len(record) < storeDigestBytes {
		return nil, errors.New("store record too short")
	}
	expected := storeRecord(kind, key, record[storeDigestBytes:])
	if string(expected[:storeDigestBytes]) != string(record[:storeDigestBytes]) {
		return nil, errors.New("store record digest mismatch")
	}
	return record[storeDigestBytes:], nil
}

func encodeStoreBody(value any) ([]byte, error) {
	body, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	if len(body) > maximumStoreRecord {
		return nil, errors.New("store record exceeds the size limit")
	}
	return body, nil
}

// buildStorePlan validates the runtime documents of every cell and returns the records they need. Nothing is
// written here, so a document that fails validation leaves the store untouched.
func buildStorePlan(cells []storeCell) (storePlan, error) {
	return buildStorePlanWith(cells, nil)
}

// buildStorePlanWith is buildStorePlan with the records a memo already holds for unchanged domains.
func buildStorePlanWith(cells []storeCell, memo *activationMemo) (storePlan, error) {
	if len(cells) > maximumStoreCells {
		return storePlan{}, errors.New("too many cells for the runtime store")
	}
	plan := storePlan{Hosts: map[string][]byte{}, Certs: map[string][]byte{}, Lists: map[string][]byte{}, Index: map[string]map[string][]byte{}, Meta: map[string]storeCellMeta{}}
	seen := map[string]bool{}
	for _, cell := range cells {
		if !validPoolName(cell.Name) || seen[cell.Name] {
			return storePlan{}, errors.New("invalid or duplicate runtime store cell")
		}
		seen[cell.Name] = true
		hosts, _ := cell.Runtime["hosts"].(map[string]any)
		certificates, _ := cell.Runtime["certificates"].(map[string]any)
		lists, _ := cell.Runtime["ip_lists"].(map[string]any)
		index := make(map[string][]byte, len(hosts))
		for name, config := range hosts {
			if name == "" || len(name) > 253 {
				return storePlan{}, errors.New("invalid runtime store hostname")
			}
			record, err := memo.record(storeHostsDatabase, name, config)
			if err != nil {
				return storePlan{}, fmt.Errorf("host %s: %w", name, err)
			}
			if previous, ok := plan.Hosts[name]; ok && string(previous) != string(record) {
				return storePlan{}, errors.New("two cells carry different records for one hostname")
			}
			plan.Hosts[name] = record
			index[name] = storeRecordDigest(record)
		}
		for id, certificate := range certificates {
			record, err := memo.record(storeCertsDatabase, id, certificate)
			if err != nil {
				return storePlan{}, fmt.Errorf("certificate %s: %w", id, err)
			}
			if previous, ok := plan.Certs[id]; ok && string(previous) != string(record) {
				return storePlan{}, errors.New("two cells carry different records for one certificate")
			}
			plan.Certs[id] = record
		}
		for id, list := range lists {
			body, err := encodeStoreBody(list)
			if err != nil {
				return storePlan{}, fmt.Errorf("ip list %s: %w", id, err)
			}
			record := storeRecord(storeListsDatabase, id, body)
			if previous, ok := plan.Lists[id]; ok && string(previous) != string(record) {
				return storePlan{}, errors.New("two cells carry different records for one ip list")
			}
			plan.Lists[id] = record
		}
		plan.Index[cell.Name] = index
		versions := map[string]string{}
		if raw, ok := cell.Runtime["dataset_versions"].(map[string]string); ok {
			versions = raw
		}
		plan.Meta[cell.Name] = storeCellMeta{SchemaVersion: storeSchemaVersion, Identity: cell.Identity, Sequence: cell.Sequence, HostCount: len(hosts), DatasetVersions: versions}
	}
	return plan, nil
}

// cellRuntimeIdentity is the content identity of a cell runtime: a digest of the document with its sequence
// and identity blanked, so it changes only when what the cell serves changes. The mode is part of it, so that
// switching the runtime store on or off never carries over a file written in the other mode.
func cellRuntimeIdentity(runtime map[string]any, storeMode bool) (string, error) {
	delete(runtime, "generation_id")
	runtime["sequence"] = uint64(0)
	base, err := json.Marshal(runtime)
	if err != nil {
		return "", err
	}
	if storeMode {
		base = append(base, []byte("|runtime-store")...)
	}
	return digest(base), nil
}

// storeCellPointer is the small file a cell reads instead of its whole runtime when the store is on. Its
// schema version is 2, so a cell image that does not know the store refuses it and keeps its last valid state.
func storeCellPointer(runtime map[string]any, cell, identity, storeID, subdirectory string, sequence uint64, hostCount int) map[string]any {
	pointer := map[string]any{
		"schema_version": 2, "sequence": sequence, "generation_id": identity,
		"hosts": map[string]any{}, "certificates": map[string]any{}, "ip_lists": map[string]any{},
		"store": map[string]any{"cell": cell, "store_id": storeID, "host_count": hostCount},
	}
	if subdirectory != "" {
		pointer["store"].(map[string]any)["path"] = subdirectory
	}
	if versions, ok := runtime["dataset_versions"]; ok {
		pointer["dataset_versions"] = versions
	}
	return pointer
}

func sortedKeys[V any](in map[string]V) []string {
	keys := make([]string, 0, len(in))
	for key := range in {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

// runtimeStoreFault is set only by same-package failure-injection tests.
var runtimeStoreFault func(string) error

func failRuntimeStore(stage string) error {
	if runtimeStoreFault != nil {
		return runtimeStoreFault(stage)
	}
	return nil
}

var errStoreUnavailable = errors.New("this edge agent was built without the runtime store (cgo is required)")
