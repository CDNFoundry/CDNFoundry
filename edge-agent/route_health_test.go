package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestRouteLagCountsOnlyWhileTheSourceAnswers(t *testing.T) {
	const limit = time.Minute
	start := time.Unix(1_700_000_000, 0)
	at := func(seconds int) time.Time { return start.Add(time.Duration(seconds) * time.Second) }

	var outage lagClock
	outage.observe(at(0), 11, 10)
	outage.lag(limit)
	outage.lost()
	if outage.lag(limit) != 0 || outage.stale {
		t.Fatal("an outage that began while the host was behind must not make it stale")
	}
	var silent lagClock
	silent.observe(at(0), 11, 10)
	silent.lag(limit)
	if silent.lag(limit) != 0 || silent.stale {
		t.Fatal("a source that stopped answering must not make the host stale")
	}

	// A long silence between two answers does not count, even without a reported failure.
	var gap lagClock
	gap.observe(at(0), 11, 10)
	gap.lag(limit)
	gap.observe(at(3600), 12, 10)
	gap.lag(limit)
	if gap.stale {
		t.Fatal("silence must not count as lag")
	}

	var busy lagClock
	for second := 0; second <= 600; second += 5 {
		// Always one change behind, but every known target is reached.
		head := uint64(100 + second)
		busy.observe(at(second), head, head-5)
		busy.lag(limit)
		if busy.stale {
			t.Fatalf("steady change was taken for staleness at %ds", second)
		}
	}

	var stuck lagClock
	for second := 0; second <= 61; second++ {
		stuck.observe(at(second), 50+uint64(second), 10)
		stuck.lag(limit)
		if stuck.stale != (second > 60) {
			t.Fatalf("stale=%v at %ds", stuck.stale, second)
		}
	}
	stuck.lost()
	stuck.lag(limit)
	if !stuck.stale {
		t.Fatal("a stale host stays stale until it catches up")
	}
	stuck.observe(at(4001), 200, 200)
	if stuck.lag(limit) != 0 || stuck.stale {
		t.Fatal("catching up clears staleness")
	}
	// State that appeared since the last answer counts from a little before the host learned of it, and never more.
	var late lagClock
	late.observe(at(0), 10, 10)
	late.observe(at(40), 11, 10)
	late.lag(limit)
	late.observe(at(97), 11, 10)
	if late.lag(limit) != limit || late.stale {
		t.Fatalf("lag=%v stale=%v at the limit", late.lag(limit), late.stale)
	}
	late.observe(at(98), 11, 10)
	late.lag(limit)
	if !late.stale {
		t.Fatal("a host behind past the limit is stale")
	}

	var off lagClock
	off.observe(at(0), 2, 1)
	off.lag(0)
	off.observe(at(9000), 2, 1)
	off.lag(0)
	if off.stale {
		t.Fatal("a zero limit turns the check off")
	}
}

func TestOnlyControlFaultsStopTheLagClock(t *testing.T) {
	for name, err := range map[string]error{
		"status": &httpStatusError{Code: 503}, "transport": &url.Error{Op: "Get", Err: errors.New("refused")},
		"network": &net.OpError{Op: "dial", Err: errors.New("unreachable")}, "deadline": context.DeadlineExceeded,
	} {
		if !controlFault(err) {
			t.Errorf("%s must count as the control plane's fault", name)
		}
	}
	_, readOnly := os.Create(filepath.Join(t.TempDir(), "missing", "file"))
	for _, local := range []error{errors.New("activation failed"), readOnly, &os.PathError{Op: "mkdir", Path: "x", Err: syscall.EACCES}, &os.PathError{Op: "write", Path: "x", Err: syscall.ENOSPC}} {
		if controlFault(local) {
			t.Fatalf("a local failure is the host's own: %v", local)
		}
	}
	h := &routeHealth{}
	h.noteSync(2, 1)
	h.noteSyncFailure(&os.PathError{Op: "mkdir", Path: "x", Err: syscall.EACCES})
	if !h.artifacts.behind() {
		t.Fatal("a local failure keeps the lag clock")
	}
	h.noteSyncFailure(candidateError{errors.New("bad content")})
	if h.artifacts.behind() {
		t.Fatal("invalid content fails on every host and must not count")
	}
}

func TestRouteDecisionWithdrawsQuicklyAndReturnsSlowly(t *testing.T) {
	h := &routeHealth{cfg: routeConfig{hold: 30 * time.Second}, serving: true}
	now := time.Unix(1_700_000_000, 0)
	step := func(reasons ...string) bool {
		now = now.Add(time.Second)
		h.decide(now, reasons)
		return h.serving
	}
	if !step(reasonCells) || !step(reasonCells) || !step() || !step(reasonCells) || !step(reasonCells) {
		t.Fatal("fewer than three bad checks in a row must not withdraw")
	}
	if step(reasonCells) || h.reasons[0] != reasonCells {
		t.Fatal("the third bad check in a row withdraws")
	}
	// A flapping cell never earns the hold time.
	for range 100 {
		if step() || step() || step(reasonCells) {
			t.Fatal("a flapping host must stay withdrawn")
		}
	}
	for range 30 {
		if step() {
			t.Fatal("returned before the hold time")
		}
		if h.reasons[0] != reasonRecovering {
			t.Fatalf("reasons %v", h.reasons)
		}
	}
	if !step() || len(h.reasons) != 0 {
		t.Fatal("a host healthy for the hold time serves again")
	}
	for _, immediate := range []string{reasonRequested, reasonStale} {
		h.serving = true
		if step(immediate) {
			t.Fatalf("%s withdraws at once", immediate)
		}
	}
	h.artifacts.observe(now, 2, 1)
	if h.pause(time.Minute) != routeBehindPoll {
		t.Fatal("a host that is behind asks again soon")
	}
	h.cfg.storeLag, h.artifacts.since = time.Minute, time.Now().Add(-59*time.Second)
	if wait := h.pause(time.Minute); wait > 2*time.Second {
		t.Fatalf("the confirmation must follow the limit closely, waits %s", wait)
	}
	h.artifacts.lost()
	if h.pause(time.Minute) != time.Minute {
		t.Fatal("an unreachable control plane keeps the backoff")
	}
}

func routeFixture(t *testing.T, listen string, ready *bool, generation *string) (*httptest.Server, string) {
	t.Helper()
	listener, err := net.Listen("tcp", listen)
	if err != nil {
		t.Skipf("cannot listen on %s: %v", listen, err)
	}
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		if request.URL.Path != "/health-state" || request.Header.Get("X-Edge-Status-Token") != "token" || !*ready {
			writer.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = writer.Write([]byte(`{"name":"cell-01","status":"ready","active_generation":"` + *generation + `"}`))
	}))
	server.Listener.Close()
	server.Listener = listener
	server.Start()
	t.Cleanup(server.Close)
	return server, server.URL + "/passive-failures"
}

func TestRouteCellsOverIPv4AndIPv6(t *testing.T) {
	for _, listen := range []string{"127.0.0.1:0", "[::1]:0"} {
		ready, generation := true, "abc"
		_, status := routeFixture(t, listen, &ready, &generation)
		h := &routeHealth{cfg: routeConfig{statusURLs: []string{status}, statusToken: "token", runtimeDir: t.TempDir()}, http: &http.Client{Timeout: time.Second}}
		if !h.cellsServe(context.Background()) {
			t.Fatalf("%s: a ready cell serves", listen)
		}
		ready = false
		if h.cellsServe(context.Background()) {
			t.Fatalf("%s: no ready cell", listen)
		}
	}
}

func TestRouteNeedsOneReadyCellForEveryServiceAddress(t *testing.T) {
	ready, generation := true, "abc"
	_, status := routeFixture(t, "127.0.0.1:0", &ready, &generation)
	runtimeDir := t.TempDir()
	current := filepath.Join(runtimeDir, "current")
	if err := os.Mkdir(current, 0o755); err != nil {
		t.Fatal(err)
	}
	gateway := `{"routes":[{"address":"192.0.2.10","cell":"cell-01"},{"address":"192.0.2.10","cell":"cell-02"},{"address":"2001:db8::10","cell":"cell-02"}]}`
	if err := os.WriteFile(filepath.Join(current, "gateway.json"), []byte(gateway), 0o600); err != nil {
		t.Fatal(err)
	}
	serve := func(addresses map[string]bool) bool {
		h := &routeHealth{cfg: routeConfig{statusURLs: []string{status}, statusToken: "token", runtimeDir: runtimeDir, addresses: addresses}, http: &http.Client{Timeout: time.Second}}
		return h.cellsServe(context.Background())
	}
	if serve(nil) {
		t.Fatal("the second address has no ready cell")
	}
	if !serve(map[string]bool{"192.0.2.10": true}) {
		t.Fatal("one ready cell of the named address is enough")
	}
	generation = "bootstrap"
	if serve(map[string]bool{"192.0.2.10": true}) {
		t.Fatal("a cell that loaded nothing does not serve")
	}
}

func TestRouteOnTheHostNetworkNeedsTheHoldingCellToHoldItsAddresses(t *testing.T) {
	directory := t.TempDir()
	runtimeDir := filepath.Join(directory, "runtime")
	if err := os.MkdirAll(filepath.Join(runtimeDir, "current"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(runtimeDir, "current", hostListenFile), []byte("cell-01 192.0.2.10\ncell-01 2001:db8::10\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("unix", filepath.Join(directory, "cell-01.sock"))
	if err != nil {
		t.Fatal(err)
	}
	digest := listenDigest([]string{"192.0.2.10", "2001:db8::10"})
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
		_, _ = writer.Write([]byte(`{"name":"cell-01","status":"ready","active_generation":"abc","listen_digest":"` + digest + `"}`))
	}))
	server.Listener.Close()
	server.Listener = listener
	server.Start()
	defer server.Close()
	h := &routeHealth{cfg: routeConfig{statusURLs: []string{"http://cell-01:9080/passive-failures"}, runtimeDir: runtimeDir, hostNetwork: true},
		cells: &http.Client{Timeout: time.Second, Transport: cellSocketClient(directory).Transport}}
	if !h.cellsServe(context.Background()) {
		t.Fatal("the holding cell holds its addresses")
	}
	digest = listenDigest(nil)
	if !h.cellsServe(context.Background()) {
		t.Fatal("a handover is tolerated for the grace time")
	}
	h.unheldSince = time.Now().Add(-hostListenerGrace)
	if h.cellsServe(context.Background()) {
		t.Fatal("addresses that stay unheld withdraw the host")
	}
}

func verifyStatement(t *testing.T, dir string) string {
	t.Helper()
	body, err := os.ReadFile(filepath.Join(dir, routeHealthFile))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(body)), "\n")
	public, err := os.ReadFile(filepath.Join(dir, routeHealthKey))
	if err != nil {
		t.Fatal(err)
	}
	block, _ := pem.Decode(public)
	key, err := x509.ParsePKIXPublicKey(block.Bytes)
	if err != nil {
		t.Fatal(err)
	}
	signature, err := base64.StdEncoding.DecodeString(lines[1])
	digest := sha256.Sum256([]byte(lines[0]))
	if err != nil || !ecdsa.VerifyASN1(key.(*ecdsa.PublicKey), digest[:], signature) {
		t.Fatal("the statement does not verify")
	}
	return lines[0]
}

func TestRouteStatementIsSignedShortLivedAndCarriedOverARestart(t *testing.T) {
	ready, generation := true, "abc"
	_, status := routeFixture(t, "127.0.0.1:0", &ready, &generation)
	root := t.TempDir()
	runtimeDir := filepath.Join(root, "runtime")
	if err := os.MkdirAll(filepath.Join(runtimeDir, "current"), 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := routeConfig{dir: filepath.Join(root, "health"), stateDir: root, runtimeDir: runtimeDir, edgeID: "edge-a", statusURLs: []string{status}, statusToken: "token", hold: 5 * time.Second}
	now := time.Now()
	h, err := newRouteHealth(cfg, now)
	if err != nil {
		t.Fatal(err)
	}
	for second := 0; second <= 5; second++ {
		if err := h.tick(context.Background(), now.Add(time.Duration(second)*time.Second)); err != nil {
			t.Fatal(err)
		}
		if second == 0 && !strings.Contains(verifyStatement(t, cfg.dir), "state=withdraw") {
			t.Fatal("a new host starts withdrawn")
		}
	}
	statement := verifyStatement(t, cfg.dir)
	issued := now.Add(5 * time.Second).Unix()
	if statement != "v1 state=serve issued="+strconv.FormatInt(issued, 10)+" expires="+strconv.FormatInt(issued+5, 10)+" edge=edge-a reasons=-" {
		t.Fatalf("statement %q", statement)
	}
	if info, err := os.Stat(filepath.Join(cfg.dir, routeHealthFile)); err != nil || info.Mode().Perm() != 0o644 {
		t.Fatal("the route speaker must be able to read the statement")
	}
	again, err := newRouteHealth(cfg, now.Add(10*time.Second))
	if err != nil || !again.serving {
		t.Fatal("a restarted agent carries a fresh serve over", err)
	}
	if later, err := newRouteHealth(cfg, now.Add(10*time.Minute)); err != nil || later.serving {
		t.Fatal("an old serve is not carried over", err)
	}

	// Drain through the control plane and local maintenance both withdraw, and both survive a control outage as files.
	yes, no := true, false
	again.noteControlRequest(&yes)
	again.noteControlRequest(nil)
	if !slices.Contains(again.check(context.Background()), reasonRequested) {
		t.Fatal("a drained edge withdraws")
	}
	again.noteControlRequest(&no)
	if err := runRouteRequest(root, true); err != nil || !slices.Contains(again.check(context.Background()), reasonRequested) {
		t.Fatal("local maintenance withdraws", err)
	}
	if err := runRouteRequest(root, false); err != nil || len(again.check(context.Background())) != 0 {
		t.Fatal("restore clears the request", err)
	}
}

func TestRouteUplinkSaturationIsSustainedAndClearsWellBelow(t *testing.T) {
	directory := t.TempDir()
	h := &routeHealth{cfg: routeConfig{uplinkMbps: 8, uplinkPercent: 90, uplinkStatistics: directory}}
	now := time.Unix(1_700_000_000, 0)
	var sent uint64
	step := func(bytes uint64) bool {
		now, sent = now.Add(time.Second), sent+bytes
		_ = os.WriteFile(filepath.Join(directory, "rx_bytes"), []byte("0\n"), 0o600)
		_ = os.WriteFile(filepath.Join(directory, "tx_bytes"), []byte(strconv.FormatUint(sent, 10)+"\n"), 0o600)
		return h.checkUplink(now)
	}
	step(0)
	for index := 1; index <= routeUplinkSustain; index++ {
		if step(1_000_000) != (index == routeUplinkSustain) {
			t.Fatalf("saturated at sample %d", index)
		}
	}
	if !step(850_000) {
		t.Fatal("85 percent is not yet clear")
	}
	if step(100_000) {
		t.Fatal("10 percent clears")
	}
}

func TestRouteDiskMinimum(t *testing.T) {
	h := &routeHealth{cfg: routeConfig{diskPaths: []string{t.TempDir()}}}
	if h.checkDisk() {
		t.Fatal("zero turns the check off")
	}
	h.cfg.diskMinimum = 101
	if !h.checkDisk() {
		t.Fatal("below the minimum")
	}
}

func TestRouteHealthIsOffByDefault(t *testing.T) {
	c := &client{dir: t.TempDir()}
	if err := c.configureRouteHealth(); err != nil || c.routes != nil {
		t.Fatal("route health must be off unless asked for", err)
	}
	// Every hook the agent calls is safe with it off.
	c.routes.noteSync(2, 1)
	c.routes.noteApplied(2)
	c.routes.noteSyncFailure(errors.New("x"))
	c.routes.noteControlRequest(new(bool))
	c.noteRouteLog(time.Now())
	if c.routes.report() != nil {
		t.Fatal("no report when off")
	}
	t.Setenv("EDGE_ANYCAST_HEALTH", "true")
	if err := c.configureRouteHealth(); err == nil {
		t.Fatal("route health needs cell status addresses")
	}
}
