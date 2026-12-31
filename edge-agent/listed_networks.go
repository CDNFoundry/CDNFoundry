package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

// The networks of the public lists that domains may act on. They travel like the crawler data set: one signed document per PoP, kept
// on disk, optional, and replaced only by one that verifies and validates.
const (
	listedNetworksScope   = "listed-networks"
	listedNetworksKey     = "listed_networks"
	listedNetworksRefresh = time.Minute
	maximumListedSources  = 4
)

var listedSourcePattern = regexp.MustCompile(`^[a-z][a-z0-9_]{0,39}$`)

type listedNetworks struct {
	SchemaVersion int              `json:"schema_version"`
	Lists         []map[string]any `json:"lists"`
}

type storedListedNetworks struct {
	Checksum string         `json:"checksum"`
	Networks listedNetworks `json:"networks"`
}

func (c *client) listedNetworksPath() string { return filepath.Join(c.dir, "listed-networks.json") }

func validateListedNetworks(set listedNetworks) error {
	if set.SchemaVersion != 1 || len(set.Lists) > maximumListedSources {
		return errors.New("invalid listed networks")
	}
	seen := map[string]bool{}
	for _, list := range set.Lists {
		name, _ := list["name"].(string)
		expires, known := list["expires_at"].(float64)
		if !listedSourcePattern.MatchString(name) || seen[name] || !known || expires <= 0 {
			return errors.New("invalid listed networks entry")
		}
		seen[name] = true
		if _, err := validateIPList(list); err != nil {
			return err
		}
	}
	return nil
}

func (c *client) loadListedNetworks() {
	if c.listedLoaded {
		return
	}
	c.listedLoaded = true
	body, err := os.ReadFile(c.listedNetworksPath())
	if err != nil {
		return
	}
	var stored storedListedNetworks
	if json.Unmarshal(body, &stored) == nil && stored.Checksum != "" && validateListedNetworks(stored.Networks) == nil {
		c.listed, c.listedChecksum = stored.Networks, stored.Checksum
	}
}

// syncListedNetworks fetches the set at most once a minute and reports whether the held set changed.
func (c *client) syncListedNetworks() bool {
	c.loadListedNetworks()
	if time.Since(c.listedFetched) < listedNetworksRefresh {
		return false
	}
	c.listedFetched = time.Now()
	payload, checksum, err := c.fetchSignedSet("/edge/v1/listed-networks", listedNetworksScope, c.listedChecksum)
	if payload == nil && err == nil {
		return false
	}
	var set listedNetworks
	if err == nil {
		err = json.Unmarshal(payload, &set)
	}
	if err == nil {
		err = validateListedNetworks(set)
	}
	if err == nil {
		err = atomicJSON(c.listedNetworksPath(), storedListedNetworks{Checksum: checksum, Networks: set})
	}
	if err != nil {
		logger.Error("listed networks rejected; the previous set stays active", "event", "listed_networks_rejected", "edge_id", c.id.EdgeID, "error", err.Error())
		return false
	}
	changed := len(set.Lists) > 0 || len(c.listed.Lists) > 0
	c.listed, c.listedChecksum = set, checksum
	logger.Info("listed networks updated", "event", "listed_networks_updated", "edge_id", c.id.EdgeID, "checksum", checksum, "lists", len(set.Lists))
	return changed
}

func applyListedNetworks(runtimes map[string]map[string]any, set listedNetworks) {
	if len(set.Lists) > 0 {
		applyDataSet(runtimes, listedNetworksKey, map[string]any{"lists": set.Lists})
	}
}
