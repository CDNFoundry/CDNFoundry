//go:build cgo

package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"testing"
)

func storeHost(domain string, revision int) map[string]any {
	return map[string]any{"domain": domain, "domain_id": 7, "revision": revision, "settings": map[string]any{"enabled": true},
		"tls": map[string]any{"mode": "custom", "certificate_id": "cert-1"}, "origin": map[string]any{"host": "origin.example"}}
}

func storeRuntime(hosts ...string) map[string]any {
	configs := map[string]any{}
	for _, host := range hosts {
		configs[host] = storeHost(host, 1)
	}
	return map[string]any{"schema_version": 1, "hosts": configs,
		"certificates": map[string]any{"cert-1": map[string]any{"id": "cert-1", "certificate_pem": "PEM", "private_key_pem": "KEY"}},
		"ip_lists":     map[string]any{"7": map[string]any{"allow": []any{"192.0.2.0/24"}}}}
}

func applyCells(t *testing.T, directory string, sequence uint64, runtimes map[string]map[string]any) error {
	t.Helper()
	cells := []storeCell{}
	for name, runtime := range runtimes {
		cells = append(cells, storeCell{Name: name, Identity: fmt.Sprintf("identity-%s-%d", name, sequence), Sequence: sequence, Runtime: runtime})
	}
	plan, err := buildStorePlan(cells)
	if err != nil {
		return err
	}
	_, _, err = applyRuntimeStore(directory, 64<<20, plan)
	return err
}

func TestStoreRoundTripAndIncrementalWrite(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "store")
	if err := applyCells(t, directory, 1, map[string]map[string]any{"cell-01": storeRuntime("a.test", "b.test"), "cell-02": storeRuntime("b.test", "c.test")}); err != nil {
		t.Fatal(err)
	}
	for cell, hosts := range map[string][]string{"cell-01": {"a.test", "b.test"}, "cell-02": {"b.test", "c.test"}} {
		for _, host := range hosts {
			config, err := readRuntimeStoreHost(directory, cell, host)
			if err != nil || config["domain"] != host {
				t.Fatalf("%s on %s: %v %v", host, cell, config, err)
			}
		}
	}
	// A cell reads only its own hostnames.
	if config, err := readRuntimeStoreHost(directory, "cell-01", "c.test"); config != nil || err != nil {
		t.Fatalf("cell-01 must not see c.test: %v %v", config, err)
	}
	// The same plan again writes no host, certificate or list record; one changed host writes one record.
	plan, _ := buildStorePlan([]storeCell{{Name: "cell-01", Identity: "i", Sequence: 2, Runtime: storeRuntime("a.test", "b.test")}, {Name: "cell-02", Identity: "i", Sequence: 2, Runtime: storeRuntime("b.test", "c.test")}})
	if _, changed, err := applyRuntimeStore(directory, 64<<20, plan); err != nil || changed != 0 {
		t.Fatalf("unchanged plan changed %d records: %v", changed, err)
	}
	next := storeRuntime("a.test", "b.test")
	next["hosts"].(map[string]any)["a.test"] = storeHost("a.test", 2)
	plan, _ = buildStorePlan([]storeCell{{Name: "cell-01", Identity: "i2", Sequence: 3, Runtime: next}, {Name: "cell-02", Identity: "i", Sequence: 2, Runtime: storeRuntime("b.test", "c.test")}})
	// cell-01 loses nothing but a.test changes, and cell-02 is unchanged.
	if _, changed, err := applyRuntimeStore(directory, 64<<20, plan); err != nil || changed != 2 {
		t.Fatalf("one host change wrote %d records (the record and its index entry): %v", changed, err)
	}
	if config, _ := readRuntimeStoreHost(directory, "cell-01", "a.test"); config == nil || config["revision"].(float64) != 2 {
		t.Fatalf("changed host was not stored: %v", config)
	}
}

func TestStoreRemovesHostsAndUnassignedCells(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "store")
	if err := applyCells(t, directory, 1, map[string]map[string]any{"cell-01": storeRuntime("a.test", "b.test"), "cell-02": storeRuntime("c.test")}); err != nil {
		t.Fatal(err)
	}
	if err := applyCells(t, directory, 2, map[string]map[string]any{"cell-01": storeRuntime("a.test")}); err != nil {
		t.Fatal(err)
	}
	for _, probe := range [][2]string{{"cell-01", "b.test"}, {"cell-02", "c.test"}} {
		if config, err := readRuntimeStoreHost(directory, probe[0], probe[1]); config != nil || err != nil {
			t.Fatalf("%v should be gone: %v %v", probe, config, err)
		}
	}
	if config, _ := readRuntimeStoreHost(directory, "cell-01", "a.test"); config == nil {
		t.Fatal("a.test must remain")
	}
}

// A failure at any point before the commit leaves every reader on the previous state.
func TestStoreFailureKeepsPreviousState(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "store")
	if err := applyCells(t, directory, 1, map[string]map[string]any{"cell-01": storeRuntime("a.test")}); err != nil {
		t.Fatal(err)
	}
	runtimeStoreFault = func(stage string) error {
		if stage == "before_commit" {
			return errors.New("injected")
		}
		return nil
	}
	defer func() { runtimeStoreFault = nil }()
	if err := applyCells(t, directory, 2, map[string]map[string]any{"cell-01": storeRuntime("a.test", "new.test")}); err == nil {
		t.Fatal("the injected failure must surface")
	}
	if config, _ := readRuntimeStoreHost(directory, "cell-01", "new.test"); config != nil {
		t.Fatal("an aborted transaction must not be visible")
	}
	if config, _ := readRuntimeStoreHost(directory, "cell-01", "a.test"); config == nil || config["revision"].(float64) != 1 {
		t.Fatalf("previous state lost: %v", config)
	}
	// A record that fails validation is refused before any write.
	huge := storeRuntime("a.test")
	huge["hosts"].(map[string]any)["big.test"] = map[string]any{"blob": string(make([]byte, maximumStoreRecord+1))}
	if err := applyCells(t, directory, 3, map[string]map[string]any{"cell-01": huge}); err == nil {
		t.Fatal("an oversize record must be refused")
	}
	if config, _ := readRuntimeStoreHost(directory, "cell-01", "big.test"); config != nil {
		t.Fatal("a refused plan must not be visible")
	}
}

func TestStoreRefusesSequenceRegression(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "store")
	if err := applyCells(t, directory, 5, map[string]map[string]any{"cell-01": storeRuntime("a.test")}); err != nil {
		t.Fatal(err)
	}
	if err := applyCells(t, directory, 4, map[string]map[string]any{"cell-01": storeRuntime("b.test")}); err == nil {
		t.Fatal("a lower sequence must be refused")
	}
	if config, _ := readRuntimeStoreHost(directory, "cell-01", "a.test"); config == nil {
		t.Fatal("the refused plan must leave the store as it was")
	}
}

func TestStoreRecordsAreBoundToTheirKey(t *testing.T) {
	record := storeRecord("hosts", "a.test", []byte(`{"domain":"a.test"}`))
	if _, err := verifyStoreRecord("hosts", "a.test", record); err != nil {
		t.Fatal(err)
	}
	if _, err := verifyStoreRecord("hosts", "b.test", record); err == nil {
		t.Fatal("a record moved to another hostname must be refused")
	}
	record[len(record)-3] ^= 0xff
	if _, err := verifyStoreRecord("hosts", "a.test", record); err == nil {
		t.Fatal("a flipped byte must be refused")
	}
}

func TestStoreRefusesDifferentRecordsForOneHostname(t *testing.T) {
	other := storeRuntime("a.test")
	other["hosts"].(map[string]any)["a.test"] = storeHost("a.test", 9)
	if _, err := buildStorePlan([]storeCell{{Name: "cell-01", Runtime: storeRuntime("a.test")}, {Name: "cell-02", Runtime: other}}); err == nil {
		t.Fatal("two cells must not disagree about one hostname")
	}
}

// With the store on, an activation writes one transaction and small pointer files; an unchanged cell keeps its
// hardlinked pointer, and a change confined to one cell rewrites only that cell's pointer.
func TestActivationWithStoreWritesPointersAndCarriesUnchangedCells(t *testing.T) {
	dir := t.TempDir()
	assignments := map[string]string{}
	for slot := 1; slot <= 4; slot++ {
		assignments[fmt.Sprintf("cell-%02d", slot)] = "shared-default"
	}
	c := &client{dir: dir, runtimeDir: filepath.Join(dir, "runtime"), cellAssignments: assignments, storeDir: filepath.Join(dir, "store"), storeMapBytes: 64 << 20}
	first := state{Sequence: 1, Domains: map[string]json.RawMessage{}}
	for id := 1; id <= 40; id++ {
		first.Domains[strconv.Itoa(id)] = largeDomain(id, 1)
	}
	if err := c.activate(first); err != nil {
		t.Fatal(err)
	}
	var pointer struct {
		SchemaVersion int `json:"schema_version"`
		Sequence      uint64
		Hosts         map[string]any `json:"hosts"`
		Store         struct {
			Cell      string `json:"cell"`
			HostCount int    `json:"host_count"`
		} `json:"store"`
	}
	body, err := os.ReadFile(filepath.Join(c.runtimeDir, "current", "cell-03.json"))
	if err != nil || json.Unmarshal(body, &pointer) != nil || pointer.SchemaVersion != 2 || len(pointer.Hosts) != 0 || pointer.Store.Cell != "cell-03" {
		t.Fatalf("pointer file: %s %v", body, err)
	}
	// Domain 3 is served by cell-04 (id%8+1); its hostname must be readable from the store for that cell only.
	if config, err := readRuntimeStoreHost(c.storeDir, "cell-04", "www.d3.test"); err != nil || config == nil || config["domain"] != "d3.test" {
		t.Fatalf("host not in store: %v %v", config, err)
	}
	if config, _ := readRuntimeStoreHost(c.storeDir, "cell-01", "www.d3.test"); config != nil {
		t.Fatal("another cell must not see it")
	}
	next := state{Sequence: 2, Domains: map[string]json.RawMessage{}}
	for key, raw := range first.Domains {
		next.Domains[key] = raw
	}
	next.Domains["3"] = largeDomain(3, 2)
	if err := c.activate(next); err != nil {
		t.Fatal(err)
	}
	fresh := []string{}
	for slot := 1; slot <= 4; slot++ {
		name := fmt.Sprintf("cell-%02d.json", slot)
		if _, links := inode(t, filepath.Join(c.runtimeDir, "current", name)); links == 1 {
			fresh = append(fresh, name)
		}
	}
	if len(fresh) != 1 || fresh[0] != "cell-04.json" {
		t.Fatalf("only the cell that serves the changed domain gets a new pointer, got %v", fresh)
	}
}

// Turning the store off writes whole cell files again: the identity carries the mode, so a pointer is never reused.
func TestTurningTheStoreOffWritesWholeRuntimeFiles(t *testing.T) {
	dir := t.TempDir()
	c := &client{dir: dir, runtimeDir: filepath.Join(dir, "runtime"), cellAssignments: map[string]string{"cell-01": "shared-default", "cell-02": "shared-default"}, storeDir: filepath.Join(dir, "store"), storeMapBytes: 64 << 20}
	s := state{Sequence: 1, Domains: map[string]json.RawMessage{"1": largeDomain(8, 1)}}
	if err := c.activate(s); err != nil {
		t.Fatal(err)
	}
	c.storeDir = ""
	s.Sequence = 2
	if err := c.activate(s); err != nil {
		t.Fatal(err)
	}
	body, _ := os.ReadFile(filepath.Join(c.runtimeDir, "current", "cell-01.json"))
	var whole struct {
		SchemaVersion int            `json:"schema_version"`
		Hosts         map[string]any `json:"hosts"`
	}
	if json.Unmarshal(body, &whole) != nil || whole.SchemaVersion != 1 || len(whole.Hosts) != 1 {
		t.Fatalf("expected a whole runtime file after turning the store off: %s", body)
	}
}

func TestStoreStatusReportsSizeAndRefusedWrites(t *testing.T) {
	if (&client{}).storeStatus() != nil {
		t.Fatal("a host without the store reports none")
	}
	directory := t.TempDir()
	agent := &client{storeDir: directory, storeMapBytes: 64 << 20}
	before := storeWriteFailures.Load()
	plan := storePlan{Hosts: map[string][]byte{}, Certs: map[string][]byte{}, Lists: map[string][]byte{},
		Meta: map[string]storeCellMeta{"cell-01": {SchemaVersion: storeSchemaVersion, Sequence: 5}}}
	if _, _, err := applyRuntimeStore(directory, 64<<20, plan); err != nil {
		t.Fatal(err)
	}
	status := agent.storeStatus()
	if status["map_bytes"] != uint64(64<<20) || status["last_write_failed"] != false || status["write_failures"] != before {
		t.Fatalf("status after a write: %v", status)
	}
	if size, _ := status["data_bytes"].(int64); size <= 0 {
		t.Fatalf("data size: %v", status["data_bytes"])
	}
	if size, _ := status["volume_bytes"].(uint64); size == 0 {
		t.Fatalf("volume size: %v", status["volume_bytes"])
	}
	plan.Meta["cell-01"] = storeCellMeta{SchemaVersion: storeSchemaVersion, Sequence: 4}
	if _, _, err := applyRuntimeStore(directory, 64<<20, plan); err == nil {
		t.Fatal("a lower sequence must be refused")
	}
	status = agent.storeStatus()
	if status["last_write_failed"] != true || status["write_failures"] != before+1 {
		t.Fatalf("status after a refused write: %v", status)
	}
}
