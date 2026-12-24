package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

const testListedNetworks = `{"lists":[{"expires_at":4102444800,"name":"spamhaus_drop","v4":[3221225984,3221226239],"v6":[536939960,0,0,0,536939960,4294967295,4294967295,4294967295]}],"schema_version":1}`

func TestListedNetworksAreVerifiedStoredAndKeptWhenADeliveryFails(t *testing.T) {
	control := newFakeControl(t)
	reply := testListedNetworks
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if reply == "" {
			http.Error(w, "down", http.StatusServiceUnavailable)
			return
		}
		serveSignedDocument(w, r, control.private, listedNetworksScope, reply)
	}))
	t.Cleanup(server.Close)
	c := &client{base: server.URL, dir: t.TempDir(), http: server.Client(), id: identity{PublicKey: control.public}}

	if !c.syncListedNetworks() || len(c.listed.Lists) != 1 {
		t.Fatalf("first fetch: %+v", c.listed)
	}
	held := c.listedChecksum
	for _, broken := range []string{
		"",
		`not json`,
		`{"lists":[],"schema_version":2}`,
		strings.Replace(testListedNetworks, "[3221225984,3221226239]", "[3221226239,3221225984]", 1),
		strings.Replace(testListedNetworks, `"expires_at":4102444800,`, ``, 1),
		strings.Replace(testListedNetworks, `spamhaus_drop`, `Spam haus`, 1),
	} {
		reply = broken
		c.listedFetched = time.Time{}
		if c.syncListedNetworks() || c.listedChecksum != held || len(c.listed.Lists) != 1 {
			t.Fatalf("%q replaced the held set", broken)
		}
	}
	restarted := &client{base: c.base, dir: c.dir, http: c.http, id: c.id}
	if restarted.syncListedNetworks() || len(restarted.listed.Lists) != 1 {
		t.Fatalf("a restarted agent starts from the stored set: %+v", restarted.listed)
	}
	reply = `{"lists":[],"schema_version":1}`
	c.listedFetched = time.Time{}
	if !c.syncListedNetworks() || len(c.listed.Lists) != 0 {
		t.Fatal("turning the feature off must withdraw the set")
	}
}

func TestADocumentSignedForAnotherDataSetIsRefused(t *testing.T) {
	control := newFakeControl(t)
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		serveSignedDocument(w, r, control.private, crawlerRangesScope, testListedNetworks)
	}))
	t.Cleanup(server.Close)
	c := &client{base: server.URL, dir: t.TempDir(), http: server.Client(), id: identity{PublicKey: control.public}}
	if c.syncListedNetworks() || len(c.listed.Lists) != 0 {
		t.Fatal("a crawler document must not become a list of networks to act on")
	}
}

func TestListedNetworksSitBesideTheCrawlerSetAndAreAbsentWhenEmpty(t *testing.T) {
	pools := map[string]map[string]any{"cell-01": {}}
	applyListedNetworks(pools, listedNetworks{})
	if len(pools["cell-01"]) != 0 {
		t.Fatalf("an empty set must change nothing: %v", pools)
	}
	var crawlers crawlerRanges
	var set listedNetworks
	if json.Unmarshal([]byte(testCrawlerRanges), &crawlers) != nil || json.Unmarshal([]byte(testListedNetworks), &set) != nil {
		t.Fatal("the fixtures must be valid")
	}
	applyCrawlerRanges(pools, crawlers)
	applyListedNetworks(pools, set)
	plan, err := buildStorePlan([]storeCell{{Name: "cell-01", Identity: "a", Runtime: pools["cell-01"]}})
	if err != nil || plan.Lists[crawlerRangesKey] == nil || plan.Lists[listedNetworksKey] == nil {
		t.Fatalf("the runtime store must carry both sets: %v", err)
	}
}
