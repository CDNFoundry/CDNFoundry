//go:build cgo

package main

import (
	"encoding/json"
	"path/filepath"
	"reflect"
	"testing"
)

func memoDomainFixture(id int, cell, origin, tls string) json.RawMessage {
	body, _ := json.Marshal(map[string]any{
		"schema_version": 1, "domain_id": id, "domain": "d" + string(rune('0'+id)) + ".test", "revision": 1,
		"pools": []string{"shared-default"}, "cells": []string{cell}, "tls": json.RawMessage(tls),
		"hostnames": []any{map[string]any{"hostname": "www.d" + string(rune('0'+id)) + ".test", "origin": map[string]any{"host": origin},
			"load_balancing": map[string]any{"pools": []any{map[string]any{"origins": []any{map[string]any{"host": "pool." + origin}}}}}}},
	})
	return body
}

// Reusing the compiled form of an unchanged domain must give exactly what compiling everything gives.
func TestAnActivationThatReusesUnchangedDomainsWritesWhatAFullCompileWrites(t *testing.T) {
	managed := `{"mode":"managed","certificate":{"id":"c1","certificate_pem":"PEM"}}`
	first := map[string]json.RawMessage{
		"1": memoDomainFixture(1, "cell-01", "one.example.com", managed),
		"2": memoDomainFixture(2, "cell-02", "two.example.com", `{"mode":"disabled"}`),
	}
	keys := map[string]string{}
	policy := originPolicy{}
	memo := newActivationMemo()
	compare := func(step string, domains map[string]json.RawMessage) map[string]map[string]any {
		t.Helper()
		s := state{Sequence: 4, Domains: domains}
		_, whole, err := compileRuntime(s, keys)
		if err != nil {
			t.Fatal(step, err)
		}
		for _, runtime := range whole {
			applyOriginPolicy(runtime, policy)
		}
		if _, err := memo.certificateIDs(s); err != nil {
			t.Fatal(step, err)
		}
		memo.begin(policy)
		_, reused, err := compileRuntimeWith(s, keys, memo)
		if err != nil {
			t.Fatal(step, err)
		}
		for _, runtime := range reused {
			applyOriginPolicy(runtime, policy)
		}
		if !reflect.DeepEqual(whole, reused) {
			t.Fatalf("%s: the runtimes differ", step)
		}
		var cells []storeCell
		for _, name := range sortedKeys(whole) {
			cells = append(cells, storeCell{Name: name, Runtime: whole[name]})
		}
		expected, err := buildStorePlan(cells)
		if err != nil {
			t.Fatal(step, err)
		}
		actual, err := buildStorePlanWith(cells, memo)
		if err != nil {
			t.Fatal(step, err)
		}
		if !reflect.DeepEqual(expected.Hosts, actual.Hosts) || !reflect.DeepEqual(expected.Certs, actual.Certs) || !reflect.DeepEqual(expected.Index, actual.Index) {
			t.Fatalf("%s: the store records differ", step)
		}
		memo.sweep(keys)
		return reused
	}

	compare("first", first)
	compare("unchanged", first)
	keys = map[string]string{"c1": "KEY"}
	runtime := compare("the key arrives", first)
	if runtime["cell-01"]["certificates"].(map[string]any)["c1"] == nil {
		t.Fatal("the certificate was not picked up once its key arrived")
	}
	policy = originPolicy{BlockedAddresses: []string{"192.0.2.9"}}
	runtime = compare("the origin policy changes", first)
	pools := runtime["cell-01"]["hosts"].(map[string]any)["www.d1.test"].(map[string]any)["load_balancing"].(map[string]any)["pools"].([]any)
	pooled := pools[0].(map[string]any)["origins"].([]any)[0].(map[string]any)
	if !reflect.DeepEqual(pooled["blocked_addresses"], []string{"192.0.2.9"}) {
		t.Fatalf("an origin of a pool does not carry the new policy: %v", pooled)
	}
	changed := map[string]json.RawMessage{"1": first["1"], "2": memoDomainFixture(2, "cell-01", "other.example.com", `{"mode":"disabled"}`)}
	compare("one domain changes", changed)
	compare("one domain is removed", map[string]json.RawMessage{"1": first["1"]})
	if len(memo.domains) != 1 {
		t.Fatalf("the memo keeps %d documents for one domain", len(memo.domains))
	}
}

// The identity of a cell changes with what it serves and only then, so an unchanged cell is not reloaded.
func TestCellIdentityFromRecordDigestsFollowsContent(t *testing.T) {
	dir := t.TempDir()
	c := &client{dir: dir, runtimeDir: filepath.Join(dir, "runtime"), storeDir: filepath.Join(dir, "store"), storeMapBytes: 64 << 20, memo: newActivationMemo(),
		cellAssignments: map[string]string{"cell-01": "shared-default", "cell-02": "shared-default"}}
	domains := map[string]json.RawMessage{
		"1": memoDomainFixture(1, "cell-01", "one.example.com", `{"mode":"disabled"}`),
		"2": memoDomainFixture(2, "cell-02", "two.example.com", `{"mode":"disabled"}`),
	}
	pointers := func() (uint64, uint64) {
		first, _ := inode(t, filepath.Join(c.runtimeDir, "current", "cell-01.json"))
		second, _ := inode(t, filepath.Join(c.runtimeDir, "current", "cell-02.json"))
		return first, second
	}
	if err := c.activate(state{Sequence: 1, Domains: domains}); err != nil {
		t.Fatal(err)
	}
	firstBefore, secondBefore := pointers()
	domains["2"] = memoDomainFixture(2, "cell-02", "other.example.com", `{"mode":"disabled"}`)
	if err := c.activate(state{Sequence: 2, Domains: domains}); err != nil {
		t.Fatal(err)
	}
	firstAfter, secondAfter := pointers()
	if firstAfter != firstBefore || secondAfter == secondBefore {
		t.Fatal("only the cell whose domain changed gets a new file")
	}
	config, err := readRuntimeStoreHost(c.storeDir, "cell-02", "www.d2.test")
	if err != nil || config["origin"].(map[string]any)["host"] != "other.example.com" {
		t.Fatalf("the store does not hold the change: %v %v", config, err)
	}
}
