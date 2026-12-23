package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Host network mode (EDGE_HOST_NETWORK): the cells listen on the pool service addresses themselves and the gateway
// holds no listener. It is off by default and needs the runtime store. A pool is one address set served by one cell:
// every cell of a pool holds the pool's whole content, and the first one holds its addresses, so the others are
// standbys and no cell ever binds another pool's address.
const (
	hostListenFile       = "listen.txt"
	hostBindingsFile     = "gateway-bindings.json"
	hostNetworkMaxListen = 64
	// A cell that has not taken its addresses yet is reported as not serving only after this long, so the short
	// handover between the gateway and the cells does not remove the PoP from DNS.
	hostListenerGrace = 10 * time.Second
)

type hostNetwork struct {
	// expected is the digest of the addresses each cell must hold, from the last published generation.
	expected map[string]string
	since    time.Time
}

func (c *client) configureHostNetwork() error {
	if directory := env("EDGE_CELL_SOCKET_DIR", ""); directory != "" {
		if !filepath.IsAbs(directory) {
			return errors.New("EDGE_CELL_SOCKET_DIR must be an absolute path")
		}
		c.cellHTTP = cellSocketClient(directory)
	}
	if env("EDGE_HOST_NETWORK", "false") != "true" {
		return nil
	}
	if c.storeDir == "" {
		return errors.New("EDGE_HOST_NETWORK=true needs EDGE_RUNTIME_STORE=true")
	}
	if c.cellHTTP == nil {
		return errors.New("EDGE_HOST_NETWORK=true needs EDGE_CELL_SOCKET_DIR")
	}
	c.host = &hostNetwork{}
	return nil
}

// cellSocketClient reaches a cell that has no container network through the unix socket it creates in the shared
// directory: http://cell-01:9080/... dials DIRECTORY/cell-01.sock. Any other host is refused.
func cellSocketClient(directory string) *http.Client {
	return &http.Client{Timeout: 15 * time.Second, Transport: &http.Transport{
		DisableKeepAlives: true,
		DialContext: func(ctx context.Context, _, address string) (net.Conn, error) {
			name, _, err := net.SplitHostPort(address)
			if err != nil || !validCellName(name) {
				return nil, fmt.Errorf("not a cell address: %q", address)
			}
			return (&net.Dialer{Timeout: 3 * time.Second}).DialContext(ctx, "unix", filepath.Join(directory, name+".sock"))
		},
	}}
}

func (c *client) cellClient() *http.Client {
	if c.cellHTTP != nil {
		return c.cellHTTP
	}
	return c.http
}

// restoreHostBindings reads the bindings of the last successful refresh. Without them a host that restarts while
// control is unreachable would publish no listener, where the gateway keeps its last valid map.
func (c *client) restoreHostBindings() {
	if c.host == nil || c.gatewayBindingsConfigured || c.gatewayBindings != "" {
		return
	}
	body, err := os.ReadFile(filepath.Join(c.dir, hostBindingsFile))
	var bindings []gatewayBinding
	if err == nil && len(body) <= 64<<10 && json.Unmarshal(body, &bindings) == nil {
		c.gatewayBindings = string(body)
	}
}

func (c *client) saveHostBindings() error {
	if c.host == nil {
		return nil
	}
	return writeAtomic(filepath.Join(c.dir, hostBindingsFile), []byte(c.gatewayBindings))
}

// planHostListeners decides which cell holds which address and gives every cell of a pool the pool's whole content.
// It refuses one address in two pools, because only the address separates pools in this mode. The pools map is
// changed only for cells named in a binding; the returned map lists the sorted addresses of each bound cell.
func planHostListeners(raw string, assignments map[string]string, pools map[string]map[string]any, sequence uint64) (map[string][]string, error) {
	var bindings []gatewayBinding
	if len(raw) > 64<<10 || json.Unmarshal([]byte(raw), &bindings) != nil || len(bindings) > 32 {
		return nil, errors.New("invalid gateway bindings")
	}
	addressPool := map[string]string{}
	cellPool := map[string]string{}
	poolCells := map[string][]string{}
	poolAddresses := map[string][]string{}
	for _, binding := range bindings {
		address := net.ParseIP(binding.Address)
		if address == nil || address.IsUnspecified() || address.IsMulticast() || !validPoolName(binding.Pool) || len(binding.Cells) < 1 || len(binding.Cells) > 32 {
			return nil, errors.New("host network mode needs a service address and cells for every binding")
		}
		text := address.String()
		if other, seen := addressPool[text]; seen {
			if other != binding.Pool {
				return nil, fmt.Errorf("address %s is bound by two pools; host network mode separates pools by address", text)
			}
			continue
		}
		addressPool[text] = binding.Pool
		poolAddresses[binding.Pool] = append(poolAddresses[binding.Pool], text)
		for _, cell := range binding.Cells {
			if _, known := assignments[cell.Name]; !known || !validCellName(cell.Name) {
				return nil, errors.New("invalid gateway cell binding")
			}
			if other, seen := cellPool[cell.Name]; seen && other != binding.Pool {
				return nil, fmt.Errorf("%s is bound by two pools", cell.Name)
			} else if !seen {
				cellPool[cell.Name] = binding.Pool
				poolCells[binding.Pool] = append(poolCells[binding.Pool], cell.Name)
			}
		}
	}
	if len(addressPool) > hostNetworkMaxListen {
		return nil, errors.New("too many service addresses for host network mode")
	}
	listeners := map[string][]string{}
	for _, pool := range sortedKeys(poolCells) {
		// A cell the agent assigns to the pool but that is drained is in no binding; its domains still belong to the pool.
		sources := []string{pool}
		sources = append(sources, poolCells[pool]...)
		for cell, assigned := range assignments {
			if assigned == pool && cellPool[cell] == "" {
				sources = append(sources, cell)
			}
		}
		sort.Strings(sources[1:])
		merged, err := mergeRuntimes(pools, sources, sequence)
		if err != nil {
			return nil, err
		}
		for _, cell := range poolCells[pool] {
			copied := make(map[string]any, len(merged))
			for key, value := range merged {
				copied[key] = value
			}
			pools[cell] = copied
		}
		addresses := poolAddresses[pool]
		sort.Strings(addresses)
		// Bindings list cells in slot order; the first one holds the pool's addresses.
		listeners[poolCells[pool][0]] = addresses
	}
	return listeners, nil
}

func mergeRuntimes(pools map[string]map[string]any, sources []string, sequence uint64) (map[string]any, error) {
	hosts, certificates, lists := map[string]any{}, map[string]any{}, map[string]any{}
	ranges := 0
	for _, source := range sources {
		runtime := pools[source]
		if runtime == nil {
			continue
		}
		for target, key := range map[*map[string]any]string{&hosts: "hosts", &certificates: "certificates"} {
			values, _ := runtime[key].(map[string]any)
			for name, value := range values {
				(*target)[name] = value
			}
		}
		values, _ := runtime["ip_lists"].(map[string]any)
		for domain, value := range values {
			if _, seen := lists[domain]; seen {
				continue
			}
			count, err := validateIPLists(value)
			if err != nil {
				return nil, err
			}
			if ranges += count; ranges > maximumIPListRangesPerCell {
				return nil, errors.New("ip lists exceed the cell budget")
			}
			lists[domain] = value
		}
	}
	encoded, err := json.Marshal(lists)
	if err != nil {
		return nil, err
	}
	checksum := sha256.Sum256(encoded)
	return map[string]any{"schema_version": 1, "sequence": sequence, "hosts": hosts, "certificates": certificates, "ip_lists": lists,
		"dataset_versions": map[string]string{"ip_lists": hex.EncodeToString(checksum[:])}}, nil
}

// writeHostGeneration writes the two files a host network generation carries instead of the gateway map: an empty
// map, which makes the gateway release its listeners while it finishes the connections it already relays, and the
// addresses each cell must hold.
func writeHostGeneration(directory, generationID string, revision uint64, listeners map[string][]string) error {
	var lines strings.Builder
	for _, cell := range sortedKeys(listeners) {
		for _, address := range listeners[cell] {
			lines.WriteString(cell + " " + address + "\n")
		}
	}
	if err := writeAtomic(filepath.Join(directory, hostListenFile), []byte(lines.String())); err != nil {
		return err
	}
	return atomicJSON(filepath.Join(directory, "gateway.json"), map[string]any{
		"schema_version": 1, "revision": revision, "generation_id": generationID, "listeners": []string{}, "routes": []any{},
	})
}

// listenDigest is what a cell reports once its running configuration holds exactly these addresses. The cell
// computes it the same way (docker/openresty/host-network.sh): the sorted addresses joined by newlines.
func listenDigest(addresses []string) string {
	sum := sha256.Sum256([]byte(strings.Join(addresses, "\n")))
	return hex.EncodeToString(sum[:])
}

func (h *hostNetwork) publish(listeners map[string][]string) {
	h.expected = make(map[string]string, len(listeners))
	for cell, addresses := range listeners {
		h.expected[cell] = listenDigest(addresses)
	}
}

// serving reports whether every bound cell holds its addresses, tolerating a mismatch shorter than the grace.
func (h *hostNetwork) serving(cells []map[string]any, now time.Time) bool {
	held := map[string]string{}
	for _, cell := range cells {
		name, _ := cell["name"].(string)
		capacity, _ := cell["capacity"].(map[string]any)
		held[name], _ = capacity["listen_digest"].(string)
	}
	var missing []string
	for cell, digest := range h.expected {
		if held[cell] != digest {
			missing = append(missing, cell)
		}
	}
	if len(missing) == 0 {
		h.since = time.Time{}
		return true
	}
	if h.since.IsZero() {
		h.since = now
	}
	if now.Sub(h.since) < hostListenerGrace {
		return true
	}
	sort.Strings(missing)
	logger.Warn("cells do not hold their service addresses", "event", "host_listeners_missing", "error_code", "host_listeners_missing", "cells", strconv.Quote(strings.Join(missing, ",")))
	return false
}

// servingCells adds, in host network mode, the cell that holds a pool's addresses to a command aimed at other cells
// of that pool, because it is the one that answers their domains.
func (c *client) servingCells(names []string) []string {
	if c.host == nil || len(names) == 0 {
		return names
	}
	var bindings []gatewayBinding
	if json.Unmarshal([]byte(c.gatewayBindings), &bindings) != nil {
		return names
	}
	result := append([]string{}, names...)
	for _, binding := range bindings {
		for _, cell := range binding.Cells {
			if containsString(names, cell.Name) && !containsString(result, binding.Cells[0].Name) {
				result = append(result, binding.Cells[0].Name)
			}
		}
	}
	return result
}
