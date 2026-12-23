package main

import (
	"bufio"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Route health is an optional, off by default, signed statement of this host: "serve" or "withdraw". The operator's own route
// speaker reads it and announces or withdraws the site's prefixes. The agent never runs BGP and never changes a route.
//
// The statement expires after a few seconds, so a stopped or hung agent means withdraw. A control-plane or hub outage alone
// never withdraws a host: the store counts as too old only while the source answers and names newer state than the host holds.

const (
	routeHealthFile = "route-health"
	routeHealthKey  = "route-health.pub"
	routeSigningKey = "route-health.key"
	// The request files live in the agent state directory, so a restart or a control outage keeps the last instruction.
	routeLocalWithdraw   = "route-withdraw-local"
	routeControlWithdraw = "route-withdraw-control"

	routeHealthInterval = time.Second
	routeHealthValidity = 5 * time.Second
	routeProbeTimeout   = time.Second
	// routeFailures consecutive bad checks withdraw; one slow answer does not.
	routeFailures = 3
	// routeResume is how old a "serve" statement may be for a restarted agent to carry it over without waiting out the hold.
	routeResume = time.Minute
	// routeContactGap is the longest silence between two answers of the source over which lag keeps counting.
	routeContactGap = 2 * time.Minute
	// routeBehindPoll is how soon the agent asks again while it is behind, so lag is confirmed soon after it passes the limit.
	routeBehindPoll = 3 * time.Second
	// routeConfirmAfter is how long past the limit the confirming request is made.
	routeConfirmAfter   = 250 * time.Millisecond
	routeUplinkSustain  = 10
	routeUplinkRecovery = 15
)

const (
	reasonRequested  = "requested"
	reasonNotSynced  = "not_synced"
	reasonCells      = "cells_not_ready"
	reasonGateway    = "gateway_not_ready"
	reasonStale      = "store_stale"
	reasonDisk       = "disk_full"
	reasonUplink     = "uplink_saturated"
	reasonRecovering = "recovering"
)

type routeConfig struct {
	dir, stateDir, runtimeDir, edgeID string
	statusURLs                        []string
	statusToken, gatewayStatusURL     string
	addresses                         map[string]bool
	diskPaths                         []string
	storeLag, hold                    time.Duration
	diskMinimum, uplinkMbps           int
	uplinkPercent                     int
	uplinkStatistics                  string
	// cellTransport reaches cells that have only a unix socket, and hostNetwork says they hold the service addresses
	// themselves, with no gateway in the path.
	cellTransport http.RoundTripper
	hostNetwork   bool
}

// lagClock measures how long the host has been behind one known target. The time is taken only between answers of the source,
// so silence proves nothing, and it restarts at each target the host reaches, so steady change is not mistaken for staleness.
type lagClock struct {
	head, applied, target uint64
	since, contact        time.Time
	stale                 bool
}

func (l *lagClock) observe(now time.Time, head, applied uint64) {
	if !l.contact.IsZero() && now.Sub(l.contact) > routeContactGap {
		l.since = time.Time{}
	} else if !l.contact.IsZero() && l.applied >= l.head && head > applied {
		// The newer state appeared after the last answer. Count a little of that wait, so a host that learns of it late
		// under load is not confirmed late.
		l.since = now.Add(-min(now.Sub(l.contact), routeBehindPoll))
	}
	l.head, l.applied, l.contact = max(head, applied), applied, now
}

// lost forgets elapsed time: an outage is not the host's lag.
func (l *lagClock) lost() { l.contact, l.since = time.Time{}, time.Time{} }

func (l *lagClock) behind() bool { return !l.contact.IsZero() && l.applied < l.head }

func (l *lagClock) lag(limit time.Duration) time.Duration {
	if l.target != 0 && l.applied >= l.target {
		l.target, l.since, l.stale = 0, time.Time{}, false
	}
	if l.applied >= l.head {
		l.since, l.stale = time.Time{}, false
		return 0
	}
	// A host that was already stale stays stale until it catches up, also through an outage.
	if l.contact.IsZero() {
		return 0
	}
	if l.target == 0 {
		l.target = l.head
	}
	if l.since.IsZero() {
		l.since = l.contact
	}
	lag := l.contact.Sub(l.since)
	if limit > 0 && lag > limit {
		l.stale = true
	}
	return lag
}

type routeHealth struct {
	cfg    routeConfig
	signer *ecdsa.PrivateKey
	http   *http.Client

	mu           sync.Mutex
	artifacts    lagClock
	log          lagClock
	serving      bool
	reasons      []string
	since        time.Time
	bad          int
	healthySince time.Time
	lagSeconds   int

	routesFrom  string
	routes      map[string][]string
	digests     map[string]string
	unheldSince time.Time
	cells       *http.Client
	uplinkBytes [2]uint64
	uplinkAt    time.Time
	uplinkOver  int
	saturated   bool
	diskFull    bool
}

func routeConfigFromEnv(c *client) (*routeConfig, error) {
	if env("EDGE_ANYCAST_HEALTH", "false") != "true" {
		return nil, nil
	}
	number := func(name string, fallback, minimum, maximum int) (int, error) {
		value, err := strconv.Atoi(env(name, strconv.Itoa(fallback)))
		if err != nil || value < minimum || value > maximum {
			return 0, fmt.Errorf("%s must be a number from %d to %d", name, minimum, maximum)
		}
		return value, nil
	}
	cfg := &routeConfig{
		dir: env("EDGE_ANYCAST_HEALTH_DIR", "/var/lib/cdnfoundry/route-health"), stateDir: c.dir, runtimeDir: c.runtimeDir, edgeID: c.id.EdgeID,
		statusURLs: c.statusURLs, statusToken: c.statusToken, gatewayStatusURL: c.gatewayStatusURL, addresses: map[string]bool{},
		diskPaths: []string{c.dir, c.runtimeDir}, uplinkStatistics: env("EDGE_ANYCAST_UPLINK_STATISTICS", "/run/uplink"),
	}
	if c.cellHTTP != nil {
		cfg.cellTransport = c.cellHTTP.Transport
	}
	cfg.hostNetwork = c.host != nil
	if c.storeDir != "" {
		cfg.diskPaths = append(cfg.diskPaths, c.storeDir)
	}
	if len(cfg.statusURLs) == 0 {
		return nil, errors.New("EDGE_ANYCAST_HEALTH needs EDGE_CELL_STATUS_URLS")
	}
	for _, address := range splitNonempty(env("EDGE_ANYCAST_ADDRESSES", "")) {
		ip := net.ParseIP(address)
		if ip == nil || len(cfg.addresses) >= 64 {
			return nil, errors.New("EDGE_ANYCAST_ADDRESSES must be at most 64 IP addresses")
		}
		cfg.addresses[ip.String()] = true
	}
	lag, err := number("EDGE_ANYCAST_STORE_LAG_SECONDS", 60, 0, 86400)
	if err != nil {
		return nil, err
	}
	hold, err := number("EDGE_ANYCAST_HOLD_SECONDS", 30, 5, 3600)
	if err != nil {
		return nil, err
	}
	if cfg.diskMinimum, err = number("EDGE_ANYCAST_DISK_MIN_FREE_PERCENT", 5, 0, 40); err != nil {
		return nil, err
	}
	if cfg.uplinkMbps, err = number("EDGE_ANYCAST_UPLINK_MBPS", 0, 0, 1_000_000); err != nil {
		return nil, err
	}
	if cfg.uplinkPercent, err = number("EDGE_ANYCAST_UPLINK_SATURATED_PERCENT", 95, 50, 100); err != nil {
		return nil, err
	}
	cfg.storeLag, cfg.hold = time.Duration(lag)*time.Second, time.Duration(hold)*time.Second
	if cfg.uplinkMbps > 0 {
		if _, _, err := uplinkCounters(cfg.uplinkStatistics); err != nil {
			return nil, fmt.Errorf("EDGE_ANYCAST_UPLINK_MBPS is set but the uplink counters cannot be read: %w", err)
		}
	}
	return cfg, nil
}

func newRouteHealth(cfg routeConfig, now time.Time) (*routeHealth, error) {
	if err := os.MkdirAll(cfg.dir, 0o755); err != nil {
		return nil, err
	}
	signer, err := routeSigner(cfg.stateDir)
	if err != nil {
		return nil, err
	}
	public, err := x509.MarshalPKIXPublicKey(&signer.PublicKey)
	if err != nil {
		return nil, err
	}
	if err := writeReadable(filepath.Join(cfg.dir, routeHealthKey), pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: public})); err != nil {
		return nil, err
	}
	h := &routeHealth{cfg: cfg, signer: signer, since: now, reasons: []string{reasonRecovering}, http: &http.Client{
		Timeout: routeProbeTimeout, Transport: &http.Transport{DisableKeepAlives: true},
	}}
	h.cells = h.http
	if cfg.cellTransport != nil {
		h.cells = &http.Client{Timeout: routeProbeTimeout, Transport: cfg.cellTransport}
	}
	h.resume(now)
	return h, nil
}

// resume carries a fresh "serve" over an agent restart, so an upgrade does not move traffic, and keeps a stale store withdrawn.
func (h *routeHealth) resume(now time.Time) {
	body, err := os.ReadFile(filepath.Join(h.cfg.dir, routeHealthFile))
	if err != nil {
		return
	}
	payload, signature, _ := strings.Cut(strings.TrimSpace(string(body)), "\n")
	decoded, err := base64.StdEncoding.DecodeString(signature)
	digest := sha256.Sum256([]byte(payload))
	if err != nil || !ecdsa.VerifyASN1(&h.signer.PublicKey, digest[:], decoded) {
		return
	}
	fields := map[string]string{}
	for _, field := range strings.Fields(payload) {
		name, value, _ := strings.Cut(field, "=")
		fields[name] = value
	}
	issued, err := strconv.ParseInt(fields["issued"], 10, 64)
	if err != nil {
		return
	}
	if fields["state"] == "serve" && now.Sub(time.Unix(issued, 0)) <= routeResume {
		h.serving, h.reasons = true, nil
	}
}

func routeSigner(stateDir string) (*ecdsa.PrivateKey, error) {
	path := filepath.Join(stateDir, routeSigningKey)
	if body, err := os.ReadFile(path); err == nil {
		if block, _ := pem.Decode(body); block != nil {
			if key, err := x509.ParseECPrivateKey(block.Bytes); err == nil {
				return key, nil
			}
		}
		return nil, errors.New("the route health signing key is not readable; remove it to create a new one")
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	encoded, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		return nil, err
	}
	return key, writeAtomic(path, pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: encoded}))
}

// writeReadable replaces a file atomically and lets the route speaker, which runs as another user, read it.
func writeReadable(path string, body []byte) error {
	temporary := path + ".tmp"
	if err := os.WriteFile(temporary, body, 0o644); err != nil {
		return err
	}
	if err := os.Chmod(temporary, 0o644); err != nil {
		return err
	}
	return os.Rename(temporary, path)
}

// noteSync records what the control plane last said is current against what this host holds.
func (h *routeHealth) noteSync(head, applied uint64) {
	if h == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	h.artifacts.observe(time.Now(), head, applied)
}

func (h *routeHealth) noteApplied(applied uint64) {
	if h == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	h.artifacts.applied = applied
}

// noteSyncFailure stops the lag clock when the failure is not this host's own: the control plane is unreachable, refusing, or
// broken, or what it sent is invalid and so fails on every host alike.
func (h *routeHealth) noteSyncFailure(err error) {
	var content candidateError
	if h == nil || !controlFault(err) && !errors.As(err, &content) {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	h.artifacts.lost()
}

func controlFault(err error) bool {
	var status *httpStatusError
	var transport *url.Error
	// Not net.Error: the operating system's error numbers satisfy it, and a full or read-only disk is the host's own.
	var network *net.OpError
	var lookup *net.DNSError
	return errors.As(err, &status) || errors.As(err, &transport) || errors.As(err, &network) || errors.As(err, &lookup) ||
		errors.Is(err, context.DeadlineExceeded) || errors.Is(err, io.ErrUnexpectedEOF)
}

// noteLog does the same for a store filled from the change log. A rejected segment is the same bad content on every host, so it
// never counts: withdrawing for it would withdraw every host at once.
func (h *routeHealth) noteLog(head, applied uint64, contact time.Time, rejected bool) {
	if h == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if rejected || contact.IsZero() {
		h.log.lost()
		return
	}
	h.log.observe(contact, head, applied)
}

// pause returns how long the agent waits before its next synchronization. A host that is behind asks again soon, and once
// more as the lag limit passes, so the confirmation does not wait for a whole poll interval.
func (h *routeHealth) pause(wait time.Duration) time.Duration {
	if h == nil {
		return wait
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, clock := range []*lagClock{&h.artifacts, &h.log} {
		if !clock.behind() {
			continue
		}
		wait = min(wait, routeBehindPoll)
		if h.cfg.storeLag > 0 && !clock.stale && !clock.since.IsZero() {
			wait = min(wait, max(time.Until(clock.since.Add(h.cfg.storeLag))+routeConfirmAfter, routeConfirmAfter))
		}
	}
	return wait
}

// noteControlRequest keeps the control plane's drain instruction. An answer without the field leaves it as it was.
func (h *routeHealth) noteControlRequest(withdraw *bool) {
	if h == nil || withdraw == nil {
		return
	}
	path := filepath.Join(h.cfg.stateDir, routeControlWithdraw)
	var err error
	if *withdraw {
		err = os.WriteFile(path, nil, 0o600)
	} else if err = os.Remove(path); errors.Is(err, os.ErrNotExist) {
		err = nil
	}
	if err != nil {
		logger.Error("route withdraw request could not be stored", "event", "route_health_request_failed", "error", err.Error())
	}
}

func (h *routeHealth) report() map[string]any {
	if h == nil {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	state := "withdraw"
	if h.serving {
		state = "serve"
	}
	reasons := h.reasons
	if reasons == nil {
		reasons = []string{}
	}
	return map[string]any{"state": state, "reasons": reasons, "since": h.since.Unix(), "store_lag_seconds": h.lagSeconds}
}

func (h *routeHealth) run(ctx context.Context) {
	ticker := time.NewTicker(routeHealthInterval)
	defer ticker.Stop()
	var lastError string
	for {
		now := time.Now()
		if err := h.tick(ctx, now); err != nil && err.Error() != lastError {
			logger.Error("route health could not be published", "event", "route_health_publish_failed", "error", err.Error())
			lastError = err.Error()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (h *routeHealth) tick(ctx context.Context, now time.Time) error {
	found := h.check(ctx)
	h.mu.Lock()
	lag := h.artifacts.lag(h.cfg.storeLag)
	logLag := h.log.lag(h.cfg.storeLag)
	h.lagSeconds = int(max(lag, logLag).Seconds())
	if h.artifacts.stale || h.log.stale {
		found = append(found, reasonStale)
	}
	h.decide(now, found)
	serving, reasons := h.serving, strings.Join(h.reasons, ",")
	h.mu.Unlock()
	return h.publish(now, serving, reasons)
}

// decide applies the hysteresis: withdraw after routeFailures bad checks in a row, at once on request or on a stale store
// (which is already a sustained state), and serve again only after the host has been healthy for the whole hold time.
func (h *routeHealth) decide(now time.Time, found []string) {
	sort.Strings(found)
	was := h.serving
	if len(found) == 0 {
		h.bad = 0
		if !h.serving {
			if h.healthySince.IsZero() {
				h.healthySince = now
			}
			h.reasons = []string{reasonRecovering}
			if now.Sub(h.healthySince) >= h.cfg.hold {
				h.serving, h.reasons = true, nil
			}
		}
	} else {
		h.healthySince = time.Time{}
		h.bad++
		if !h.serving || h.bad >= routeFailures || slices.Contains(found, reasonRequested) || slices.Contains(found, reasonStale) {
			h.serving, h.reasons = false, found
		}
	}
	if was != h.serving {
		h.since = now
		state := "withdraw"
		if h.serving {
			state = "serve"
		}
		logger.Warn("route health changed", "event", "route_health_changed", "edge_id", h.cfg.edgeID, "state", state, "reasons", strings.Join(h.reasons, ","))
	}
}

func (h *routeHealth) publish(now time.Time, serving bool, reasons string) error {
	state := "withdraw"
	if serving {
		state = "serve"
	}
	if reasons == "" {
		reasons = "-"
	}
	payload := fmt.Sprintf("v1 state=%s issued=%d expires=%d edge=%s reasons=%s", state, now.Unix(), now.Add(routeHealthValidity).Unix(), h.cfg.edgeID, reasons)
	digest := sha256.Sum256([]byte(payload))
	signature, err := ecdsa.SignASN1(rand.Reader, h.signer, digest[:])
	if err != nil {
		return err
	}
	return writeReadable(filepath.Join(h.cfg.dir, routeHealthFile), []byte(payload+"\n"+base64.StdEncoding.EncodeToString(signature)+"\n"))
}

// check returns every reason that holds now, without the store lag, which the caller adds under the lock.
func (h *routeHealth) check(ctx context.Context) []string {
	var found []string
	for _, name := range []string{routeLocalWithdraw, routeControlWithdraw} {
		if _, err := os.Stat(filepath.Join(h.cfg.stateDir, name)); err == nil {
			found = append(found, reasonRequested)
			break
		}
	}
	if _, err := os.Stat(filepath.Join(h.cfg.runtimeDir, "current")); err != nil {
		found = append(found, reasonNotSynced)
	}
	if !h.cellsServe(ctx) {
		found = append(found, reasonCells)
	}
	if h.cfg.gatewayStatusURL != "" && !h.cfg.hostNetwork && !h.gatewayReady(ctx) {
		found = append(found, reasonGateway)
	}
	if h.checkDisk() {
		found = append(found, reasonDisk)
	}
	if h.checkUplink(time.Now()) {
		found = append(found, reasonUplink)
	}
	return found
}

type cellHealth struct {
	Name       string `json:"name"`
	Status     string `json:"status"`
	Generation string `json:"active_generation"`
	Listen     string `json:"listen_digest"`
}

func (h *routeHealth) cellClient() *http.Client {
	if h.cells != nil {
		return h.cells
	}
	return h.http
}

func (h *routeHealth) probeCells(ctx context.Context) map[string]cellHealth {
	answers := make(chan cellHealth, len(h.cfg.statusURLs))
	var waiting sync.WaitGroup
	for _, status := range h.cfg.statusURLs {
		endpoint, err := url.Parse(status)
		if err != nil {
			continue
		}
		endpoint.Path, endpoint.RawQuery = "/health-state", ""
		waiting.Add(1)
		go func() {
			defer waiting.Done()
			request, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint.String(), nil)
			if err != nil {
				return
			}
			request.Header.Set("X-Edge-Status-Token", h.cfg.statusToken)
			response, err := h.cellClient().Do(request)
			if err != nil {
				return
			}
			defer response.Body.Close()
			var cell cellHealth
			if response.StatusCode == http.StatusOK && json.NewDecoder(io.LimitReader(response.Body, 4096)).Decode(&cell) == nil {
				answers <- cell
			}
		}()
	}
	waiting.Wait()
	close(answers)
	cells := map[string]cellHealth{}
	for cell := range answers {
		cells[cell.Name] = cell
	}
	return cells
}

// cellsServe requires, for every service address, at least one ready cell among those the gateway sends it to. One broken cell
// beside a healthy one keeps the host announced: moving the whole site for it could move the fault to every site in turn.
func (h *routeHealth) cellsServe(ctx context.Context) bool {
	cells := h.probeCells(ctx)
	ready := 0
	for _, cell := range cells {
		if cell.Status == "ready" {
			ready++
		}
	}
	h.loadRoutes()
	if len(h.routes) == 0 {
		return ready > 0
	}
	for _, targets := range h.routes {
		if !slices.ContainsFunc(targets, func(target string) bool {
			if !validCellName(target) {
				return ready > 0
			}
			cell := cells[target]
			return cell.Status == "ready" && cell.Generation != "" && cell.Generation != "bootstrap"
		}) {
			return false
		}
	}
	return h.addressesHeld(cells, time.Now())
}

// addressesHeld asks, on the host network, that each holding cell listens on its addresses. The handover after an address
// change is tolerated as long as the heartbeat tolerates it, because it happens on every host at once.
func (h *routeHealth) addressesHeld(cells map[string]cellHealth, now time.Time) bool {
	held := true
	for cell, digest := range h.digests {
		held = held && cells[cell].Listen == digest
	}
	if held {
		h.unheldSince = time.Time{}
		return true
	}
	if h.unheldSince.IsZero() {
		h.unheldSince = now
	}
	return now.Sub(h.unheldSince) < hostListenerGrace
}

// loadRoutes reads which cells each service address uses from the active generation, once per generation.
func (h *routeHealth) loadRoutes() {
	target, err := filepath.EvalSymlinks(filepath.Join(h.cfg.runtimeDir, "current"))
	if err != nil || target == h.routesFrom {
		return
	}
	if h.cfg.hostNetwork {
		h.loadHostRoutes(target)
		return
	}
	body, err := os.ReadFile(filepath.Join(target, "gateway.json"))
	if errors.Is(err, os.ErrNotExist) {
		h.routesFrom, h.routes = target, nil
		return
	}
	var gateway struct {
		Routes []struct {
			Address string `json:"address"`
			Cell    string `json:"cell"`
		} `json:"routes"`
	}
	if err != nil || json.Unmarshal(body, &gateway) != nil {
		return
	}
	seen := map[[2]string]bool{}
	routes := map[string][]string{}
	for _, route := range gateway.Routes {
		if len(h.cfg.addresses) > 0 && !h.cfg.addresses[route.Address] {
			continue
		}
		if key := [2]string{route.Address, route.Cell}; !seen[key] {
			seen[key] = true
			routes[route.Address] = append(routes[route.Address], route.Cell)
		}
	}
	h.routesFrom, h.routes = target, routes
}

// loadHostRoutes reads which cell holds each service address of a host network generation.
func (h *routeHealth) loadHostRoutes(target string) {
	body, err := os.ReadFile(filepath.Join(target, hostListenFile))
	if errors.Is(err, os.ErrNotExist) {
		h.routesFrom, h.routes, h.digests = target, nil, nil
		return
	}
	if err != nil {
		return
	}
	routes, held := map[string][]string{}, map[string][]string{}
	for _, line := range strings.Split(string(body), "\n") {
		cell, address, found := strings.Cut(line, " ")
		if !found {
			continue
		}
		held[cell] = append(held[cell], address)
		if len(h.cfg.addresses) == 0 || h.cfg.addresses[address] {
			routes[address] = append(routes[address], cell)
		}
	}
	digests := map[string]string{}
	for _, targets := range routes {
		for _, cell := range targets {
			// A cell reports all its addresses in one digest, in the order the agent wrote them.
			digests[cell] = listenDigest(held[cell])
		}
	}
	h.routesFrom, h.routes, h.digests = target, routes, digests
}

func (h *routeHealth) gatewayReady(ctx context.Context) bool {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, h.cfg.gatewayStatusURL, nil)
	if err != nil {
		return false
	}
	response, err := h.http.Do(request)
	if err != nil {
		return false
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return false
	}
	lines := bufio.NewScanner(io.LimitReader(response.Body, 64<<10))
	for lines.Scan() {
		if lines.Text() == "cdnfoundry_gateway_ready 1" {
			return true
		}
	}
	return false
}

// checkDisk trips below the minimum free share and clears only at twice that share.
func (h *routeHealth) checkDisk() bool {
	if h.cfg.diskMinimum == 0 {
		return false
	}
	lowest := 100.0
	for _, path := range h.cfg.diskPaths {
		var filesystem syscall.Statfs_t
		if syscall.Statfs(path, &filesystem) == nil && filesystem.Blocks > 0 {
			lowest = min(lowest, float64(filesystem.Bavail)*100/float64(filesystem.Blocks))
		}
	}
	limit := float64(h.cfg.diskMinimum)
	if h.diskFull {
		limit *= 2
	}
	h.diskFull = lowest < limit
	return h.diskFull
}

func uplinkCounters(directory string) (uint64, uint64, error) {
	var counters [2]uint64
	for index, name := range []string{"rx_bytes", "tx_bytes"} {
		body, err := os.ReadFile(filepath.Join(directory, name))
		if err != nil {
			return 0, 0, err
		}
		if counters[index], err = strconv.ParseUint(strings.TrimSpace(string(body)), 10, 64); err != nil {
			return 0, 0, err
		}
	}
	return counters[0], counters[1], nil
}

// checkUplink trips when either direction stays above the saturation share, and clears well below it.
func (h *routeHealth) checkUplink(now time.Time) bool {
	if h.cfg.uplinkMbps == 0 {
		return false
	}
	received, sent, err := uplinkCounters(h.cfg.uplinkStatistics)
	if err != nil {
		return h.saturated
	}
	previous, at := h.uplinkBytes, h.uplinkAt
	h.uplinkBytes, h.uplinkAt = [2]uint64{received, sent}, now
	seconds := now.Sub(at).Seconds()
	if at.IsZero() || seconds <= 0 || received < previous[0] || sent < previous[1] {
		return h.saturated
	}
	percent := float64(max(received-previous[0], sent-previous[1])) * 8 / seconds / (float64(h.cfg.uplinkMbps) * 1e6) * 100
	switch {
	case percent >= float64(h.cfg.uplinkPercent):
		h.uplinkOver = min(h.uplinkOver+1, routeUplinkSustain)
		h.saturated = h.saturated || h.uplinkOver >= routeUplinkSustain
	case percent < float64(h.cfg.uplinkPercent-routeUplinkRecovery):
		h.uplinkOver, h.saturated = 0, false
	default:
		h.uplinkOver = 0
	}
	return h.saturated
}

// runRouteRequest is `edge-agent --route-withdraw` and `--route-restore`: the local maintenance switch, which works without
// the control plane.
func runRouteRequest(stateDir string, withdraw bool) error {
	path := filepath.Join(stateDir, routeLocalWithdraw)
	if withdraw {
		return os.WriteFile(path, nil, 0o600)
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}

func (c *client) configureRouteHealth() error {
	cfg, err := routeConfigFromEnv(c)
	if err != nil || cfg == nil {
		return err
	}
	c.routes, err = newRouteHealth(*cfg, time.Now())
	return err
}

// noteRouteLog passes the change log position of a store filled from the log to route health. asked is when this pass read the
// log; a source that has not answered since then is an outage.
func (c *client) noteRouteLog(asked time.Time) {
	if c.routes == nil || !c.logApplyEnabled() {
		return
	}
	applied, _ := c.logAppliedSequence()
	contact := c.changeLog.contactAt
	if contact.Before(asked) {
		contact = time.Time{}
	}
	c.routes.noteLog(c.changeLog.head, applied, contact, c.logApplyBackoff(time.Now()))
}
