package main

import (
	"encoding/json"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func hostPool(names ...string) map[string]any {
	hosts, certificates := map[string]any{}, map[string]any{}
	for _, name := range names {
		hosts[name] = map[string]any{"domain": name, "tls": map[string]any{"certificate_id": "c-" + name}}
		certificates["c-"+name] = map[string]any{"id": "c-" + name}
	}
	return map[string]any{"schema_version": 1, "sequence": uint64(1), "hosts": hosts, "certificates": certificates, "ip_lists": map[string]any{}}
}

func hostNames(runtime map[string]any) string {
	hosts, _ := runtime["hosts"].(map[string]any)
	return strings.Join(sortedKeys(hosts), ",")
}

var hostAssignments = map[string]string{"cell-01": "shared-default", "cell-02": "quarantine-default", "cell-03": "shared-default", "cell-04": ""}

func hostBindings(t *testing.T, items ...string) string {
	t.Helper()
	bindings := []map[string]any{}
	for _, item := range items {
		fields := strings.Fields(item)
		cells := []map[string]any{}
		for _, cell := range fields[2:] {
			cells = append(cells, map[string]any{"name": cell, "http": "127.0.0.1:1", "https": "127.0.0.1:2"})
		}
		bindings = append(bindings, map[string]any{"address": fields[0], "pool": fields[1], "cells": cells})
	}
	raw, err := json.Marshal(bindings)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestHostListenersKeepEveryPoolOnItsOwnAddressesAndCells(t *testing.T) {
	pools := map[string]map[string]any{
		"shared-default": hostPool("a.example.com"), "cell-03": hostPool("b.example.com"),
		"quarantine-default": hostPool("bad.example.com"),
	}
	raw := hostBindings(t,
		"192.0.2.10 shared-default cell-01 cell-03", "2001:db8::10 shared-default cell-01 cell-03",
		"192.0.2.20 quarantine-default cell-02", "2001:db8::20 quarantine-default cell-02")
	listeners, err := planHostListeners(raw, hostAssignments, pools, 7)
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(listeners["cell-01"], " "); got != "192.0.2.10 2001:db8::10" {
		t.Fatalf("shared addresses: %q", got)
	}
	if got := strings.Join(listeners["cell-02"], " "); got != "192.0.2.20 2001:db8::20" {
		t.Fatalf("quarantine addresses: %q", got)
	}
	if len(listeners["cell-03"]) != 0 {
		t.Fatal("a standby cell of a pool must hold no address")
	}
	for _, cell := range []string{"cell-01", "cell-03"} {
		if got := hostNames(pools[cell]); got != "a.example.com,b.example.com" {
			t.Fatalf("%s holds %q", cell, got)
		}
		if strings.Contains(hostNames(pools[cell]), "bad.example.com") || pools[cell]["certificates"].(map[string]any)["c-bad.example.com"] != nil {
			t.Fatalf("%s holds quarantine content", cell)
		}
	}
	if got := hostNames(pools["cell-02"]); got != "bad.example.com" {
		t.Fatalf("quarantine cell holds %q", got)
	}
}

func TestHostListenersMoveToTheNextCellWhenTheFirstIsDrained(t *testing.T) {
	// A drained cell is in no binding; its domains must still be served by the pool.
	pools := map[string]map[string]any{"cell-01": hostPool("a.example.com")}
	listeners, err := planHostListeners(hostBindings(t, "192.0.2.10 shared-default cell-03"), hostAssignments, pools, 1)
	if err != nil {
		t.Fatal(err)
	}
	if len(listeners["cell-01"]) != 0 || len(listeners["cell-03"]) != 1 || hostNames(pools["cell-03"]) != "a.example.com" {
		t.Fatalf("listeners %v, standby holds %q", listeners, hostNames(pools["cell-03"]))
	}
}

func TestHostListenersRefuseBindingsThatCannotSeparatePools(t *testing.T) {
	for name, raw := range map[string]string{
		"one address in two pools": hostBindings(t, "192.0.2.10 shared-default cell-01", "192.0.2.10 quarantine-default cell-02"),
		"one cell in two pools":    hostBindings(t, "192.0.2.10 shared-default cell-01", "192.0.2.20 quarantine-default cell-01"),
		"unspecified address":      hostBindings(t, "0.0.0.0 shared-default cell-01"),
		"binding without cells":    hostBindings(t, "192.0.2.10 shared-default"),
		"unknown cell":             hostBindings(t, "192.0.2.10 shared-default cell-09"),
		"not JSON":                 "{",
	} {
		if _, err := planHostListeners(raw, hostAssignments, map[string]map[string]any{}, 1); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
}

func TestHostGenerationReleasesTheGatewayAndNamesEachCellsAddresses(t *testing.T) {
	directory := t.TempDir()
	listeners := map[string][]string{"cell-02": {"192.0.2.20"}, "cell-01": {"192.0.2.10", "2001:db8::10"}}
	if err := writeHostGeneration(directory, "00000000000000000009-0011223344556677", 9, listeners); err != nil {
		t.Fatal(err)
	}
	lines, err := os.ReadFile(filepath.Join(directory, hostListenFile))
	if err != nil || string(lines) != "cell-01 192.0.2.10\ncell-01 2001:db8::10\ncell-02 192.0.2.20\n" {
		t.Fatalf("listen file %q %v", lines, err)
	}
	var gateway map[string]any
	body, _ := os.ReadFile(filepath.Join(directory, "gateway.json"))
	if err := json.Unmarshal(body, &gateway); err != nil || len(gateway["listeners"].([]any)) != 0 || len(gateway["routes"].([]any)) != 0 {
		t.Fatalf("gateway map %s", body)
	}
	// The same vectors as tests/e2e/edge_host_network.py and the cell script.
	if got := listenDigest(nil); got != "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" {
		t.Fatalf("empty digest %s", got)
	}
}

func TestHostServingWaitsForTheCellsOnlyAfterTheGrace(t *testing.T) {
	h := &hostNetwork{}
	h.publish(map[string][]string{"cell-01": {"192.0.2.10"}})
	cell := func(digest string) []map[string]any {
		return []map[string]any{{"name": "cell-01", "capacity": map[string]any{"listen_digest": digest}}}
	}
	now := time.Unix(1000, 0)
	if !h.serving(cell(listenDigest([]string{"192.0.2.10"})), now) {
		t.Fatal("a cell that holds its address serves")
	}
	if !h.serving(cell(listenDigest(nil)), now.Add(time.Second)) {
		t.Fatal("the handover must not report the PoP down")
	}
	if h.serving(cell(listenDigest(nil)), now.Add(time.Second+hostListenerGrace)) {
		t.Fatal("a cell without its address must be reported")
	}
	if h.serving(nil, now.Add(time.Minute)) {
		t.Fatal("a silent cell must be reported")
	}
}

func TestHostNetworkNeedsTheRuntimeStore(t *testing.T) {
	t.Setenv("EDGE_HOST_NETWORK", "true")
	t.Setenv("EDGE_CELL_SOCKET_DIR", "/run/cdnfoundry-cells")
	err := (&client{}).configureHostNetwork()
	if err == nil || !strings.Contains(err.Error(), "EDGE_RUNTIME_STORE=true") {
		t.Fatalf("host network without the store: %v", err)
	}
	t.Setenv("EDGE_HOST_NETWORK", "false")
	c := &client{}
	if err := c.configureHostNetwork(); err != nil || c.host != nil {
		t.Fatalf("off must change nothing but the cell transport: %v", err)
	}
}

func TestCellClientDialsOnlyTheNamedCellSocket(t *testing.T) {
	directory := t.TempDir()
	listener, err := net.Listen("unix", filepath.Join(directory, "cell-02.sock"))
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("cell-02")) })}
	go func() { _ = server.Serve(listener) }()
	defer server.Close()
	response, err := cellSocketClient(directory).Get("http://cell-02:9080/passive-failures")
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if body, _ := io.ReadAll(response.Body); string(body) != "cell-02" {
		t.Fatalf("answered by %q", body)
	}
	if _, err := cellSocketClient(directory).Get("http://control.example.com/"); err == nil {
		t.Fatal("a name that is not a cell must be refused")
	}
}

func TestServingCellsAddsTheCellThatHoldsThePoolAddress(t *testing.T) {
	c := &client{host: &hostNetwork{}, gatewayBindings: hostBindings(t, "192.0.2.10 shared-default cell-01 cell-03", "192.0.2.20 quarantine-default cell-02")}
	if got := strings.Join(c.servingCells([]string{"cell-03"}), ","); got != "cell-03,cell-01" {
		t.Fatal(got)
	}
	if got := strings.Join(c.servingCells([]string{"cell-02"}), ","); got != "cell-02" {
		t.Fatal(got)
	}
	c.host = nil
	if got := strings.Join(c.servingCells([]string{"cell-03"}), ","); got != "cell-03" {
		t.Fatal(got)
	}
}
