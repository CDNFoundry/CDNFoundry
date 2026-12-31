package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

const testCrawlerRanges = `{"crawlers":[{"agent":"examplebot","complete":true,"current_until":4102444800,"group":"search","name":"examplebot","v4":[3221225984,3221226239],"v6":[536939960,0,0,0,536939960,4294967295,4294967295,4294967295]}],"schema_version":1}`

func crawlerClient(t *testing.T, reply *string) (*client, *int) {
	control := newFakeControl(t)
	requests := 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests++
		if *reply == "" {
			http.Error(w, "down", http.StatusServiceUnavailable)
			return
		}
		serveSignedDocument(w, r, control.private, crawlerRangesScope, *reply)
	}))
	t.Cleanup(server.Close)
	return &client{base: server.URL, dir: t.TempDir(), http: server.Client(), id: identity{PublicKey: control.public}}, &requests
}

func TestCrawlerRangesAreVerifiedStoredAndFetchedAtMostOnceAMinute(t *testing.T) {
	reply := testCrawlerRanges
	c, requests := crawlerClient(t, &reply)

	if !c.syncCrawlerRanges() || len(c.crawlers.Crawlers) != 1 {
		t.Fatalf("first fetch: %+v", c.crawlers)
	}
	if c.syncCrawlerRanges() || *requests != 1 {
		t.Fatalf("a second call within a minute must not fetch: %d requests", *requests)
	}
	c.crawlersFetched = time.Time{}
	if c.syncCrawlerRanges() || *requests != 2 {
		t.Fatalf("an unchanged set must report no change after %d requests", *requests)
	}
	restarted := &client{base: c.base, dir: c.dir, http: c.http, id: c.id}
	if restarted.syncCrawlerRanges() || len(restarted.crawlers.Crawlers) != 1 {
		t.Fatalf("a restarted agent starts from the stored set: %+v", restarted.crawlers)
	}
}

func TestAFailedOrInvalidDeliveryKeepsTheHeldCrawlerRanges(t *testing.T) {
	reply := testCrawlerRanges
	c, _ := crawlerClient(t, &reply)
	c.syncCrawlerRanges()
	held := c.crawlersChecksum
	for _, broken := range []string{
		"",
		`{"crawlers":[],"schema_version":2}`,
		strings.Replace(testCrawlerRanges, "[3221225984,3221226239]", "[3221226239,3221225984]", 1),
		strings.Replace(testCrawlerRanges, `"group":"search"`, `"group":"other"`, 1),
		strings.Replace(testCrawlerRanges, `"agent":"examplebot"`, `"agent":"Ex ample"`, 1),
		strings.Replace(testCrawlerRanges, `"complete":true,`, ``, 1),
		`not json`,
	} {
		reply = broken
		c.crawlersFetched = time.Time{}
		if c.syncCrawlerRanges() || c.crawlersChecksum != held || len(c.crawlers.Crawlers) != 1 {
			t.Fatalf("%q replaced the held set", broken)
		}
	}
	reply = `{"crawlers":[],"schema_version":1}`
	c.crawlersFetched = time.Time{}
	if !c.syncCrawlerRanges() || len(c.crawlers.Crawlers) != 0 {
		t.Fatal("turning the feature off must withdraw the set")
	}
}

func TestAControlPlaneWithoutTheEndpointNeverDelaysTheAgent(t *testing.T) {
	reply := ""
	c, _ := crawlerClient(t, &reply)
	if c.syncCrawlerRanges() || len(c.crawlers.Crawlers) != 0 {
		t.Fatal("no set may appear")
	}
	reply = `{"crawlers":[],"schema_version":1}`
	c.crawlersFetched = time.Time{}
	if c.syncCrawlerRanges() {
		t.Fatal("an empty set that replaces nothing needs no new generation")
	}
}

func TestCrawlerRangesSitBesideTheIPListsAndAbsentWhenEmpty(t *testing.T) {
	domainLists := map[string]any{"office": map[string]any{"v4": []any{}}}
	pools := map[string]map[string]any{
		"cell-01": {"ip_lists": map[string]any{"7": domainLists}},
		"cell-02": {},
	}
	applyCrawlerRanges(pools, crawlerRanges{})
	before, _ := json.Marshal(pools)
	if strings.Contains(string(before), crawlerRangesKey) {
		t.Fatalf("an empty set must change nothing: %s", before)
	}
	var set crawlerRanges
	if err := json.Unmarshal([]byte(testCrawlerRanges), &set); err != nil || validateCrawlerRanges(set) != nil {
		t.Fatal("the fixture must be valid")
	}
	applyCrawlerRanges(pools, set)
	for name, runtime := range pools {
		lists := runtime["ip_lists"].(map[string]any)
		if lists[crawlerRangesKey] == nil {
			t.Fatalf("%s has no crawler set", name)
		}
	}
	plan, err := buildStorePlan([]storeCell{{Name: "cell-01", Identity: "a", Runtime: pools["cell-01"]}})
	if err != nil || plan.Lists[crawlerRangesKey] == nil || plan.Lists["7"] == nil {
		t.Fatalf("the runtime store must carry the set as one list record: %v", err)
	}
}
