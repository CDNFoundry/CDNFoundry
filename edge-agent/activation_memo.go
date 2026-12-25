package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"reflect"
)

// An activation writes the whole runtime, so without help it parses, compiles and encodes every domain each time,
// although usually one changed. When the store is filled from the change log the agent keeps, for every domain
// document it compiled, the result and the store records, and uses them again while the document, the keys of its
// certificates and the origin policy are the same. Composing the cells from those results and comparing them with
// the store still walks every hostname; that part is cheap and is what keeps the written state complete.
//
// Every method works on a nil memo and then does the work afresh, which is how the agent behaves without it.
type activationMemo struct {
	policy  originPolicy
	domains map[[sha256.Size]byte]*memoDomain
	keys    map[string]string
	// The records of the domains the running activation composed, by hostname and by certificate id.
	hostRecords        map[string][]byte
	certificateRecords map[string][]byte
	turn               uint64
}

type memoDomain struct {
	turn uint64
	// parsed says certificateIDs was read from the document.
	parsed         bool
	certificateIDs []string
	compiled       *compiledDomain
	// keys holds the key each certificate id had when the domain was compiled; empty when it had none.
	keys               []string
	certificates       map[string]any
	unassigned         map[string]bool
	hostRecords        map[string][]byte
	certificateRecords map[string][]byte
}

func newActivationMemo() *activationMemo {
	return &activationMemo{domains: map[[sha256.Size]byte]*memoDomain{}, keys: map[string]string{}}
}

// begin starts an activation. A new origin policy changes every record, so nothing compiled before it is kept.
func (m *activationMemo) begin(policy originPolicy) {
	if m == nil {
		return
	}
	if !reflect.DeepEqual(m.policy, policy) {
		m.policy = policy
		for _, domain := range m.domains {
			domain.compiled = nil
		}
	}
	m.hostRecords, m.certificateRecords = map[string][]byte{}, map[string][]byte{}
}

func (m *activationMemo) domain(raw json.RawMessage) *memoDomain {
	sum := sha256.Sum256(raw)
	domain := m.domains[sum]
	if domain == nil {
		domain = &memoDomain{}
		m.domains[sum] = domain
	}
	domain.turn = m.turn
	return domain
}

// certificateIDs is requiredCertificateIDs that reads each unchanged document once.
func (m *activationMemo) certificateIDs(s state) ([]string, error) {
	if m == nil {
		return requiredCertificateIDs(s)
	}
	m.turn++
	seen := map[string]bool{}
	for name, raw := range s.Domains {
		domain := m.domain(raw)
		if !domain.parsed {
			ids, err := requiredCertificateIDs(state{Domains: map[string]json.RawMessage{name: raw}})
			if err != nil {
				return nil, err
			}
			domain.certificateIDs, domain.parsed = ids, true
		}
		for _, id := range domain.certificateIDs {
			seen[id] = true
		}
	}
	return sortedKeys(seen), nil
}

// key returns a private key read earlier. A certificate id never changes its key.
func (m *activationMemo) key(id string) (string, bool) {
	if m == nil {
		return "", false
	}
	key, ok := m.keys[id]
	return key, ok
}

// compile is compileDomain that reuses the result of an unchanged document. A document that fails to compile is
// not kept, so it is refused again each time.
func (m *activationMemo) compile(raw json.RawMessage, keys map[string]string, certificates map[string]any, unassigned map[string]bool) (*compiledDomain, error) {
	if m == nil {
		return compileDomain(raw, keys, certificates, unassigned)
	}
	domain := m.domain(raw)
	if !domain.parsed {
		ids, err := requiredCertificateIDs(state{Domains: map[string]json.RawMessage{"domain": raw}})
		if err != nil {
			return nil, err
		}
		domain.certificateIDs, domain.parsed = ids, true
	}
	current := domain.compiled != nil
	for index := 0; current && index < len(domain.certificateIDs); index++ {
		current = keys[domain.certificateIDs[index]] == domain.keys[index]
	}
	if !current {
		if err := m.fill(domain, raw, keys); err != nil {
			return nil, err
		}
	}
	for id, certificate := range domain.certificates {
		certificates[id] = certificate
		if record := domain.certificateRecords[id]; record != nil {
			m.certificateRecords[id] = record
		}
	}
	for id := range domain.unassigned {
		unassigned[id] = true
	}
	for name, record := range domain.hostRecords {
		m.hostRecords[name] = record
	}
	return domain.compiled, nil
}

func (m *activationMemo) fill(domain *memoDomain, raw json.RawMessage, keys map[string]string) error {
	certificates, unassigned := map[string]any{}, map[string]bool{}
	compiled, err := compileDomain(raw, keys, certificates, unassigned)
	if err != nil {
		domain.compiled = nil
		return err
	}
	// The origin policy is part of the record, so it goes in before the record is encoded.
	hosts := make(map[string]any, len(compiled.hosts))
	for _, host := range compiled.hosts {
		hosts[host.name] = host.config
	}
	applyOriginPolicy(map[string]any{"hosts": hosts}, m.policy)
	domain.compiled, domain.certificates, domain.unassigned = compiled, certificates, unassigned
	domain.hostRecords, domain.certificateRecords = map[string][]byte{}, map[string][]byte{}
	// A record that does not encode is left out; the store plan encodes it again and reports why.
	for name, config := range hosts {
		if body, err := encodeStoreBody(config); err == nil {
			domain.hostRecords[name] = storeRecord(storeHostsDatabase, name, body)
		}
	}
	for id, certificate := range certificates {
		if body, err := encodeStoreBody(certificate); err == nil {
			domain.certificateRecords[id] = storeRecord(storeCertsDatabase, id, body)
		}
	}
	domain.keys = make([]string, len(domain.certificateIDs))
	for index, id := range domain.certificateIDs {
		domain.keys[index] = keys[id]
	}
	return nil
}

// record returns the store record of a value, from the running activation when it is there.
func (m *activationMemo) record(kind, key string, value any) ([]byte, error) {
	if m != nil {
		held := m.hostRecords
		if kind == storeCertsDatabase {
			held = m.certificateRecords
		}
		if record := held[key]; record != nil {
			return record, nil
		}
	}
	body, err := encodeStoreBody(value)
	if err != nil {
		return nil, err
	}
	return storeRecord(kind, key, body), nil
}

// sweep drops what the last activation did not use.
func (m *activationMemo) sweep(keys map[string]string) {
	if m == nil {
		return
	}
	for sum, domain := range m.domains {
		if domain.turn != m.turn {
			delete(m.domains, sum)
		}
	}
	m.keys = keys
	m.hostRecords, m.certificateRecords = nil, nil
}

// cellIdentity is the content identity of one cell's runtime. With a memo it is made from the digests of the
// records, so the whole runtime is not encoded to learn whether it changed.
func (c *client) cellIdentity(runtime map[string]any) (string, error) {
	if c.memo == nil {
		return cellRuntimeIdentity(runtime, true)
	}
	delete(runtime, "generation_id")
	runtime["sequence"] = uint64(0)
	sum := sha256.New()
	sum.Write([]byte("runtime-store-records\x00"))
	for _, part := range []struct{ field, kind string }{{"hosts", storeHostsDatabase}, {"certificates", storeCertsDatabase}} {
		values, _ := runtime[part.field].(map[string]any)
		for _, name := range sortedKeys(values) {
			record, err := c.memo.record(part.kind, name, values[name])
			if err != nil {
				return "", fmt.Errorf("%s %s: %w", part.field, name, err)
			}
			fmt.Fprintf(sum, "%s\x00%s\x00", part.field, name)
			sum.Write(storeRecordDigest(record))
		}
	}
	rest, err := json.Marshal([]any{runtime["schema_version"], runtime["ip_lists"], runtime["dataset_versions"]})
	if err != nil {
		return "", err
	}
	sum.Write(rest)
	return hex.EncodeToString(sum.Sum(nil)), nil
}
