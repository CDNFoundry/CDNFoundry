package main

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"sort"
)

// Placement is computed, not delivered. The control plane publishes a `placement` object for each domain (its pools,
// its revision, and the cells it holds on the hosts where they differ from the computed ones) and an `edge_location`
// object for each host (its country, whether it serves, and the cells each pool has on it). From those a host works out
// which of its cells serve a domain, so a domain needs no per-host artifact. The ranking below must stay identical to
// core/app/Support/ComputedPlacement.php.

const (
	kindPlacement    = "placement"
	kindEdgeLocation = "edge_location"
	// maximumReplicas bounds the cells that serve one domain on one host; a host has at most 32 cells.
	maximumReplicas = 32
)

// placementObject is the body of a `placement` object.
type placementObject struct {
	Domain    string
	Revision  uint64
	Pools     []string
	Overrides map[string][]string
}

// edgeLocation is the body of an `edge_location` object.
type edgeLocation struct {
	EdgeID  string
	Country string
	Serving bool
	// Cells are the cells of this host by the pool the control plane assigned them to.
	Cells map[string][]string
}

// rankCells returns the cell names, best first: by the SHA-256 of "<domain>:<cell>", highest first, then by name.
func rankCells(domain string, cells []string) []string {
	type ranked struct{ name, hash string }
	seen := map[string]bool{}
	items := make([]ranked, 0, len(cells))
	for _, cell := range cells {
		if seen[cell] {
			continue
		}
		seen[cell] = true
		sum := sha256.Sum256([]byte(domain + ":" + cell))
		items = append(items, ranked{cell, hex.EncodeToString(sum[:])})
	}
	sort.Slice(items, func(i, j int) bool {
		if items[i].hash != items[j].hash {
			return items[i].hash > items[j].hash
		}
		return items[i].name < items[j].name
	})
	names := make([]string, len(items))
	for i, item := range items {
		names[i] = item.name
	}
	return names
}

// computeCells returns the cells of this host that serve a domain. replicas gives the cells per host of a pool and
// false when the pool object is not held. A host that does not serve, or holds no cell of the domain's pools, serves
// nothing. An override for this host replaces the computed cells, limited to cells the host really has.
func computeCells(placement placementObject, location edgeLocation, replicas func(pool string) (int, bool)) []string {
	if !location.Serving {
		return []string{}
	}
	if override, ok := placement.Overrides[location.EdgeID]; ok {
		have := map[string]bool{}
		for _, cells := range location.Cells {
			for _, cell := range cells {
				have[cell] = true
			}
		}
		out := []string{}
		for _, cell := range override {
			if have[cell] {
				out = append(out, cell)
			}
		}
		sort.Strings(out)
		return out
	}
	chosen := map[string]bool{}
	for _, pool := range placement.Pools {
		cells := location.Cells[pool]
		if len(cells) == 0 {
			continue
		}
		count, held := replicas(pool)
		if !held || count < 1 {
			count = 1
		}
		ranked := rankCells(placement.Domain, cells)
		for _, cell := range ranked[:min(count, len(ranked))] {
			chosen[cell] = true
		}
	}
	out := make([]string, 0, len(chosen))
	for cell := range chosen {
		out = append(out, cell)
	}
	sort.Strings(out)
	return out
}

// publicCountry is the country of the public header: empty unless public headers show it and the host has one.
func publicCountry(location edgeLocation, show bool) string {
	if show && validCountryCode(location.Country) {
		return location.Country
	}
	return ""
}

func validCountryCode(code string) bool {
	return len(code) == 2 && code[0] >= 'A' && code[0] <= 'Z' && code[1] >= 'A' && code[1] <= 'Z'
}

// decodePlacement checks and decodes a `placement` object keyed by its domain name.
func decodePlacement(key string, body []byte) (placementObject, error) {
	object, err := decodeObject(body)
	if err != nil {
		return placementObject{}, err
	}
	if domain, _ := object["domain"].(string); domain != key || key == "" {
		return placementObject{}, errors.New("a placement object must carry the domain that keys it")
	}
	revision, ok := object["revision"].(float64)
	if !ok || revision < 0 || revision != float64(uint64(revision)) {
		return placementObject{}, errors.New("a placement object needs a revision")
	}
	placement := placementObject{Domain: key, Revision: uint64(revision), Overrides: map[string][]string{}}
	pools, ok := object["pools"].([]any)
	if !ok || len(pools) > 16 {
		return placementObject{}, errors.New("a placement object needs a list of at most 16 pools")
	}
	for _, item := range pools {
		name, _ := item.(string)
		if !validPoolName(name) {
			return placementObject{}, errors.New("a placement object names an invalid pool")
		}
		placement.Pools = append(placement.Pools, name)
	}
	overrides, ok := object["overrides"].(map[string]any)
	if !ok || len(overrides) > 1000 {
		return placementObject{}, errors.New("a placement object needs a list of overrides")
	}
	for edgeID, item := range overrides {
		cells, ok := item.([]any)
		if !ok || len(cells) > maximumReplicas*2 || edgeID == "" || len(edgeID) > 64 {
			return placementObject{}, errors.New("a placement override needs a host and a list of cells")
		}
		for _, cell := range cells {
			name, _ := cell.(string)
			if !validCellName(name) {
				return placementObject{}, errors.New("a placement override names an invalid cell")
			}
			placement.Overrides[edgeID] = append(placement.Overrides[edgeID], name)
		}
		if placement.Overrides[edgeID] == nil {
			placement.Overrides[edgeID] = []string{}
		}
	}
	return placement, nil
}

// decodeEdgeLocation checks and decodes an `edge_location` object keyed by the host identifier.
func decodeEdgeLocation(key string, body []byte) (edgeLocation, error) {
	object, err := decodeObject(body)
	if err != nil {
		return edgeLocation{}, err
	}
	if id, _ := object["edge_id"].(string); id != key || key == "" {
		return edgeLocation{}, errors.New("a host location must carry the host that keys it")
	}
	country, _ := object["country_code"].(string)
	if country != "" && !validCountryCode(country) {
		return edgeLocation{}, errors.New("a host location needs a two letter country or none")
	}
	serving, ok := object["serving"].(bool)
	if !ok {
		return edgeLocation{}, errors.New("a host location must say whether the host serves")
	}
	pools, ok := object["cells"].(map[string]any)
	if !ok || len(pools) > maximumReplicas {
		return edgeLocation{}, errors.New("a host location must list its cells by pool")
	}
	location := edgeLocation{EdgeID: key, Country: country, Serving: serving, Cells: map[string][]string{}}
	seen := map[string]bool{}
	for pool, item := range pools {
		cells, ok := item.([]any)
		if !ok || !validPoolName(pool) {
			return edgeLocation{}, errors.New("a host location names an invalid pool")
		}
		for _, cell := range cells {
			name, _ := cell.(string)
			if !validCellName(name) || seen[name] {
				return edgeLocation{}, errors.New("a host location names an invalid or repeated cell")
			}
			seen[name] = true
			location.Cells[pool] = append(location.Cells[pool], name)
		}
	}
	return location, nil
}
