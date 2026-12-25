//go:build cgo

package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

// TestActivationScaleProbe times one activation with the runtime store on, for the first one and for one domain
// change after it. It runs only when CDNF_ACTIVATION_PROBE_DOMAINS names a count, and prints one JSON line a mode.
func TestActivationScaleProbe(t *testing.T) {
	count, err := strconv.Atoi(os.Getenv("CDNF_ACTIVATION_PROBE_DOMAINS"))
	if err != nil || count < 1 || count > 100000 {
		t.Skip("set CDNF_ACTIVATION_PROBE_DOMAINS to run the activation scale probe")
	}
	certificatePEM, chainPEM := probeCertificatePEM(t)
	key := "-----BEGIN PRIVATE KEY-----\n" + strings.Repeat("A", 220) + "\n-----END PRIVATE KEY-----\n"
	domain := func(id, revision int) json.RawMessage {
		certificate, _ := json.Marshal(map[string]any{"id": fmt.Sprintf("c%d", id), "names": []string{fmt.Sprintf("d%d.probe.test", id)},
			"certificate_pem": certificatePEM, "chain_pem": chainPEM, "expires_at": 1900000000})
		raw := fmt.Sprintf(probeDomainTemplate, id, id%8+1, certificate, probeLimits)
		return json.RawMessage(strings.Replace(raw, `"revision":1,`, fmt.Sprintf(`"revision":%d,`, revision), 1))
	}
	for _, mode := range []string{"compile_all", "reuse_unchanged"} {
		dir := t.TempDir()
		assignments := map[string]string{}
		for slot := 1; slot <= 8; slot++ {
			assignments[fmt.Sprintf("cell-%02d", slot)] = "shared-default"
		}
		c := &client{dir: dir, runtimeDir: filepath.Join(dir, "runtime"), cellAssignments: assignments, storeDir: filepath.Join(dir, "store"), storeMapBytes: 8 << 30}
		if mode == "reuse_unchanged" {
			c.memo = newActivationMemo()
		}
		if err := os.MkdirAll(c.keyDirectory(), 0o700); err != nil {
			t.Fatal(err)
		}
		s := state{Sequence: 1, Domains: make(map[string]json.RawMessage, count)}
		for index := 0; index < count; index++ {
			id := 100000 + index
			s.Domains[strconv.Itoa(id)] = domain(id, 1)
			if err := os.WriteFile(filepath.Join(c.keyDirectory(), fmt.Sprintf("c%d.pem", id)), []byte(key), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		timed := func(next state) time.Duration {
			runtime.GC()
			started := time.Now()
			if err := c.activate(next); err != nil {
				t.Fatal(err)
			}
			return time.Since(started)
		}
		cold := timed(s)
		var changes []time.Duration
		for turn := 0; turn < 3; turn++ {
			next := state{Sequence: s.Sequence + 1, Domains: make(map[string]json.RawMessage, count)}
			for name, raw := range s.Domains {
				next.Domains[name] = raw
			}
			next.Domains["100000"] = domain(100000, turn+2)
			changes = append(changes, timed(next))
			s = next
		}
		runtime.GC()
		var memory runtime.MemStats
		runtime.ReadMemStats(&memory)
		fmt.Printf("{\"mode\":%q,\"domains\":%d,\"first_ms\":%d,\"one_change_ms\":[%d,%d,%d],\"heap_mib\":%.0f}\n", mode, count,
			cold.Milliseconds(), changes[0].Milliseconds(), changes[1].Milliseconds(), changes[2].Milliseconds(), float64(memory.HeapAlloc)/1048576)
		runtime.KeepAlive(c)
	}
}
