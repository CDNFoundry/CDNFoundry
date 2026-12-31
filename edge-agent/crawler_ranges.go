package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

// The verified crawler data set is platform-wide, so the control plane delivers it once per PoP, signed, like the origin policy.
// The agent puts it beside the domains' IP lists, in the same compiled form, and only a cell looks addresses up. It is optional:
// a control plane that cannot be reached, or that does not know it, never delays an activation, and a set that does not verify or
// validate leaves the previous one in place.
const (
	crawlerRangesScope   = "crawler-ranges"
	crawlerRangesKey     = "crawlers"
	crawlerRangesRefresh = time.Minute
	maximumCrawlers      = 16
	// The most ranges all crawlers may hold together: every worker of every cell keeps its own decoded copy.
	maximumCrawlerRanges = 20000
)

var (
	crawlerNamePattern  = regexp.MustCompile(`^[a-z][a-z0-9-]{0,39}$`)
	crawlerAgentPattern = regexp.MustCompile(`^[a-z][a-z0-9._-]{2,39}$`)
)

type crawlerRanges struct {
	SchemaVersion int              `json:"schema_version"`
	Crawlers      []map[string]any `json:"crawlers"`
}

type storedCrawlerRanges struct {
	Checksum string        `json:"checksum"`
	Ranges   crawlerRanges `json:"ranges"`
}

func (c *client) crawlerRangesPath() string { return filepath.Join(c.dir, "crawler-ranges.json") }

func validateCrawlerRanges(set crawlerRanges) error {
	if set.SchemaVersion != 1 || len(set.Crawlers) > maximumCrawlers {
		return errors.New("invalid crawler data set")
	}
	total, seen := 0, map[string]bool{}
	for _, crawler := range set.Crawlers {
		name, _ := crawler["name"].(string)
		agent, _ := crawler["agent"].(string)
		group, _ := crawler["group"].(string)
		_, completeKnown := crawler["complete"].(bool)
		until, untilKnown := crawler["current_until"].(float64)
		if !crawlerNamePattern.MatchString(name) || seen[name] || !crawlerAgentPattern.MatchString(agent) ||
			(group != "search" && group != "ai") || !completeKnown || !untilKnown || until < 0 {
			return errors.New("invalid crawler entry")
		}
		seen[name] = true
		ranges, err := validateIPList(crawler)
		if err != nil {
			return err
		}
		if total += ranges; total > maximumCrawlerRanges {
			return errors.New("too many crawler ranges")
		}
	}
	return nil
}

// loadCrawlerRanges reads the last verified set from disk once, so a restarted agent keeps it while the control plane is away.
func (c *client) loadCrawlerRanges() {
	if c.crawlersLoaded {
		return
	}
	c.crawlersLoaded = true
	body, err := os.ReadFile(c.crawlerRangesPath())
	if err != nil {
		return
	}
	var stored storedCrawlerRanges
	if json.Unmarshal(body, &stored) == nil && stored.Checksum != "" && validateCrawlerRanges(stored.Ranges) == nil {
		c.crawlers, c.crawlersChecksum = stored.Ranges, stored.Checksum
	}
}

// fetchSignedSet reads one platform-wide data set. It returns no payload when the held one is current or the control plane does not
// answer, and an error when the answer does not verify.
func (c *client) fetchSignedSet(endpoint, scope, held string) ([]byte, string, error) {
	var response struct {
		Unchanged         bool   `json:"unchanged"`
		Encoded           string `json:"encoded_payload"`
		Checksum          string `json:"checksum"`
		Signature         string `json:"signature"`
		ExpiresAt         int64  `json:"expires_at"`
		DeliverySignature string `json:"delivery_signature"`
	}
	if err := c.request("GET", endpoint+"?checksum="+held, nil, &response, true); err != nil || response.Unchanged {
		return nil, "", nil
	}
	payload, err := c.verifySigned(response.Encoded, response.Checksum, response.Signature, scope, 0, response.ExpiresAt, response.DeliverySignature)
	return payload, response.Checksum, err
}

// syncCrawlerRanges fetches the set at most once a minute and reports whether the held set changed.
func (c *client) syncCrawlerRanges() bool {
	c.loadCrawlerRanges()
	if time.Since(c.crawlersFetched) < crawlerRangesRefresh {
		return false
	}
	c.crawlersFetched = time.Now()
	payload, checksum, err := c.fetchSignedSet("/edge/v1/crawler-ranges", crawlerRangesScope, c.crawlersChecksum)
	if payload == nil && err == nil {
		return false
	}
	var set crawlerRanges
	if err == nil {
		err = json.Unmarshal(payload, &set)
	}
	if err == nil {
		err = validateCrawlerRanges(set)
	}
	if err == nil {
		err = atomicJSON(c.crawlerRangesPath(), storedCrawlerRanges{Checksum: checksum, Ranges: set})
	}
	if err != nil {
		logger.Error("crawler data set rejected; the previous set stays active", "event", "crawler_ranges_rejected", "edge_id", c.id.EdgeID, "error", err.Error())
		return false
	}
	// An empty set that replaces nothing needs no new generation: the runtime files would be the same.
	changed := len(set.Crawlers) > 0 || len(c.crawlers.Crawlers) > 0
	c.crawlers, c.crawlersChecksum = set, checksum
	logger.Info("crawler data set updated", "event", "crawler_ranges_updated", "edge_id", c.id.EdgeID, "checksum", checksum, "crawlers", len(set.Crawlers))
	return changed
}

// applyCrawlerRanges puts the set beside the IP lists of every cell runtime. With no crawlers the runtime files are exactly what
// they were without the feature.
func applyCrawlerRanges(runtimes map[string]map[string]any, set crawlerRanges) {
	if len(set.Crawlers) == 0 {
		return
	}
	applyDataSet(runtimes, crawlerRangesKey, map[string]any{"crawlers": set.Crawlers})
}

func applyDataSet(runtimes map[string]map[string]any, key string, document map[string]any) {
	for _, runtime := range runtimes {
		lists, _ := runtime["ip_lists"].(map[string]any)
		if lists == nil {
			lists = map[string]any{}
			runtime["ip_lists"] = lists
		}
		lists[key] = document
	}
}
