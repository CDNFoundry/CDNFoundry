package main

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// A regional hub is the edge agent binary in relay mode. It long-polls the control plane for new segments,
// verifies each one with the platform public key and the chain before caching it, and serves the segments and
// the objects they name to the hosts of its region over mutual TLS. It holds no signing key and no private
// key material beyond its own identity, and it serves only immutable content that the reader verifies again.
//
// The hub reads the log through the control plane's edge endpoints, never from the object store: the store
// stays private to the control region, and the control plane keeps one place where authorization is decided.

const (
	hubIndexFile        = "hub-index.json"
	hubBaseFile         = "hub-base.json"
	hubSnapshotKeep     = 30 * time.Second
	hubHeartbeatEvery   = 30 * time.Second
	hubMaxWaiters       = 2000
	hubUpstreamFetches  = 8
	hubPrefetchWorkers  = 4
	hubDefaultListen    = ":8443"
	hubDefaultCacheMax  = int64(8) << 30
	hubDefaultIndexKeep = 200000
)

type hub struct {
	c        *client
	cache    *hubCache
	upstream relaySource
	control  *controlSource
	roots    *x509.CertPool
	listen   string

	purges *hubPurgeLog

	mu    sync.Mutex
	index []segmentRange // verified segments, oldest first, bounded
	// base is where the hub started when the log before it was removed: the position of a snapshot.
	base chainPosition
	// snapshot is the last snapshot list read from upstream and verified, served while upstream cannot be reached.
	snapshotBody []byte
	snapshotAt   time.Time
	indexKeep    int
	rotation     json.RawMessage
	changed      chan struct{}
	certificate  atomic.Pointer[tls.Certificate]
	// trust replaces the configured readers' authorities for new connections once control has named others.
	trust   atomic.Pointer[tls.Config]
	trusted string

	verifyMu       sync.Mutex
	waiters        atomic.Int64
	upstreamErrors atomic.Uint64
	refused        atomic.Uint64
	fetchSlots     chan struct{}
	inflight       sync.Map
	prefetch       chan []string
}

func newHub(c *client, upstream relaySource) (*hub, error) {
	maxBytes := hubDefaultCacheMax
	if value := env("EDGE_HUB_CACHE_MAX_BYTES", ""); value != "" {
		parsed, err := strconv.ParseInt(value, 10, 64)
		if err != nil {
			return nil, errors.New("EDGE_HUB_CACHE_MAX_BYTES must be a number of bytes")
		}
		maxBytes = parsed
	}
	cache, err := newHubCache(filepath.Join(env("EDGE_HUB_CACHE_DIR", "/var/lib/cdnfoundry/hub"), "cache"), maxBytes)
	if err != nil {
		return nil, err
	}
	keep := hubDefaultIndexKeep
	if value := env("EDGE_HUB_INDEX_LIMIT", ""); value != "" {
		if keep, err = strconv.Atoi(value); err != nil || keep < 10 {
			return nil, errors.New("EDGE_HUB_INDEX_LIMIT must be a number of at least 10")
		}
	}
	h := &hub{c: c, cache: cache, upstream: upstream, listen: env("EDGE_HUB_LISTEN", hubDefaultListen), indexKeep: keep,
		changed: make(chan struct{}), purges: newHubPurgeLog(), fetchSlots: make(chan struct{}, hubUpstreamFetches), prefetch: make(chan []string, 64)}
	h.loadIndex()
	if len(h.index) > 0 {
		cache.pin(segmentName(h.index[len(h.index)-1].First))
	}
	return h, nil
}

func segmentName(first uint64) string { return fmt.Sprintf("segments/%016d.json", first) }
func objectName(digest string) string { return "objects/" + digest[:2] + "/" + digest }

func (h *hub) indexPath() string {
	return filepath.Join(env("EDGE_HUB_CACHE_DIR", "/var/lib/cdnfoundry/hub"), hubIndexFile)
}

func (h *hub) basePath() string {
	return filepath.Join(filepath.Dir(h.indexPath()), hubBaseFile)
}

func (h *hub) loadIndex() {
	if stored, err := os.ReadFile(h.basePath()); err == nil {
		var base chainPosition
		if json.Unmarshal(stored, &base) == nil && hexDigest.MatchString(base.Digest) {
			h.base = base
		}
	}
	body, err := os.ReadFile(h.indexPath())
	if err != nil {
		return
	}
	var stored []segmentRange
	if json.Unmarshal(body, &stored) != nil {
		return
	}
	// The index only ever holds ranges that were verified. Trust it only while it is internally consistent.
	var position chainPosition
	for index, entry := range stored {
		if !hexDigest.MatchString(entry.Digest) || (index > 0 && checkChain(position, entry) != nil) {
			logger.Warn("hub index is inconsistent and was discarded", "event", "hub_index_discarded", "edge_id", h.c.id.EdgeID)
			return
		}
		position = chainPosition{Sequence: entry.Last, Digest: entry.Digest}
	}
	h.index = stored
}

func (h *hub) position() chainPosition {
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.index) == 0 {
		return h.base
	}
	last := h.index[len(h.index)-1]
	return chainPosition{Sequence: last.Last, Digest: last.Digest}
}

// accept records a segment that passed signature and chain verification and caches its bytes.
func (h *hub) accept(segment verifiedSegment, raw []byte) error {
	if err := h.cache.put(segmentName(segment.First), raw); err != nil {
		return err
	}
	h.mu.Lock()
	h.index = append(h.index, segment.segmentRange)
	if len(h.index) > h.indexKeep {
		h.index = append([]segmentRange(nil), h.index[len(h.index)-h.indexKeep:]...)
	}
	snapshot := h.index
	old := h.changed
	h.changed = make(chan struct{})
	h.mu.Unlock()
	close(old)
	h.cache.pin(segmentName(segment.First))
	if err := atomicJSON(h.indexPath(), snapshot); err != nil {
		return err
	}
	select {
	case h.prefetch <- segment.ObjectDigests:
	default:
		// The read-through path fetches whatever the prefetch skipped.
	}
	return nil
}

func (h *hub) lookup(first uint64) (segmentRange, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, entry := range h.index {
		if entry.First == first {
			return entry, true
		}
	}
	return segmentRange{}, false
}

// after lists verified segments past a sequence. When none exist it returns a channel that closes on the next one.
func (h *hub) after(sequence uint64, limit int) ([]segmentRange, <-chan struct{}) {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []segmentRange
	for _, entry := range h.index {
		if entry.First > sequence {
			out = append(out, entry)
			if len(out) == limit {
				break
			}
		}
	}
	return out, h.changed
}

func (h *hub) headDigest() string {
	if position := h.position(); position.Digest != "" {
		return position.Digest
	}
	return ""
}

// followUpstream is the hub's own long poll against the control plane. It never stops for an error: it backs
// off and tries again, and the hub keeps serving what it already verified.
func (h *hub) followUpstream(ctx context.Context) {
	failures := 0
	for ctx.Err() == nil {
		progressed, err := h.pollOnce(ctx)
		if err != nil {
			h.upstreamErrors.Add(1)
			failures++
			if failures == 1 || failures%12 == 0 {
				logger.Error("hub could not read the change log", "event", "hub_upstream_failed", "edge_id", h.c.id.EdgeID, "error_code", "hub_upstream_failed", "error", err.Error())
			}
			if !sleepContext(ctx, nextInterval(failures, jitter)) {
				return
			}
			continue
		}
		failures = 0
		if !progressed {
			continue // a 304 already waited on the server
		}
	}
}

func jitter() float64 { return float64(time.Now().UnixNano()%1000) / 1000 }

func sleepContext(ctx context.Context, d time.Duration) bool {
	select {
	case <-ctx.Done():
		return false
	case <-time.After(d):
		return true
	}
}

// pollOnce asks for segments after the verified position, waiting on the server when none exist, and verifies
// each one before it is cached. A segment that fails stops the batch: nothing after it can be verified.
func (h *hub) pollOnce(ctx context.Context) (bool, error) {
	position := h.position()
	listContext, cancel := context.WithTimeout(ctx, relayLongPollTimeout)
	response, err := h.upstream.get(listContext, formatListPath(position.Sequence, relayLongPollWait), maxListBytes)
	cancel()
	if err != nil {
		return false, err
	}
	if response.Status == http.StatusNotModified {
		return false, nil
	}
	var list segmentList
	if err := json.Unmarshal(response.Body, &list); err != nil {
		return false, errors.New("segment list is not valid JSON")
	}
	h.noteRotation(list)
	if list.KeyRotation != nil {
		if encoded, err := json.Marshal(list.KeyRotation); err == nil {
			h.mu.Lock()
			h.rotation = encoded
			h.mu.Unlock()
		}
	}
	for _, descriptor := range list.Data {
		if checkChain(h.position(), descriptor) != nil && h.startFromSnapshot(ctx) {
			return true, nil
		}
		if err := h.fetchAndAccept(ctx, descriptor); err != nil {
			h.refused.Add(1)
			return false, err
		}
	}
	return len(list.Data) > 0, nil
}

func (h *hub) noteRotation(list segmentList) {
	if list.KeyRotation == nil {
		return
	}
	if err := h.endorse(list.KeyRotation.PublicKey, list.KeyRotation.Endorsement); err != nil {
		logger.Warn("hub refused a signing key endorsement", "event", "hub_key_endorsement_refused", "edge_id", h.c.id.EdgeID, "error", err.Error())
	}
}

func (h *hub) fetchAndAccept(ctx context.Context, descriptor segmentRange) error {
	fetchContext, cancel := context.WithTimeout(ctx, relayRequestTimeout*2)
	defer cancel()
	response, err := h.upstream.get(fetchContext, "/edge/v1/change-log/segments/"+strconv.FormatUint(descriptor.First, 10), maxSegmentBytes)
	if err != nil {
		return err
	}
	segment, err := h.verify(response.Body)
	if err != nil {
		return fmt.Errorf("refused segment %d: %w", descriptor.First, err)
	}
	if segment.Digest != descriptor.Digest || segment.First != descriptor.First || segment.Last != descriptor.Last {
		return fmt.Errorf("refused segment %d: it is not the segment the list named", descriptor.First)
	}
	if err := checkChain(h.position(), segment.segmentRange); err != nil {
		return fmt.Errorf("refused segment %d: %w", descriptor.First, err)
	}
	return h.accept(segment, response.Body)
}

// startFromSnapshot moves the hub past segments that retention removed: it drops its index and follows from the
// position of a newer snapshot. Readers behind it load that snapshot too.
func (h *hub) startFromSnapshot(ctx context.Context) bool {
	body, err := h.snapshot(ctx, true)
	if err != nil {
		return false
	}
	snapshot, err := h.verifySnapshot(body)
	if err != nil || snapshot.Sequence <= h.position().Sequence {
		return false
	}
	base := snapshot.position()
	if atomicJSON(h.basePath(), base) != nil || atomicJSON(h.indexPath(), []segmentRange{}) != nil {
		return false
	}
	h.mu.Lock()
	h.base, h.index = base, nil
	h.mu.Unlock()
	logger.Info("hub follows the change log from a snapshot", "event", "hub_snapshot_base", "edge_id", h.c.id.EdgeID, "sequence", base.Sequence)
	return true
}

// snapshot returns the newest signed snapshot list, read from upstream at most every half minute.
func (h *hub) snapshot(ctx context.Context, fresh bool) ([]byte, error) {
	h.mu.Lock()
	body, at := h.snapshotBody, h.snapshotAt
	h.mu.Unlock()
	if !fresh && body != nil && time.Since(at) < hubSnapshotKeep {
		return body, nil
	}
	read, err := h.readThrough(ctx, "snapshot", func() ([]byte, error) {
		fetchContext, cancel := context.WithTimeout(ctx, relayRequestTimeout)
		defer cancel()
		response, err := h.upstream.get(fetchContext, snapshotPath, maxListBytes)
		if err != nil {
			return nil, err
		}
		if _, err := h.verifySnapshot(response.Body); err != nil {
			return nil, err
		}
		h.mu.Lock()
		h.snapshotBody, h.snapshotAt = response.Body, time.Now()
		h.mu.Unlock()
		return response.Body, nil
	})
	var status *httpStatusError
	if err != nil && body != nil && !(errors.As(err, &status) && status.Code == http.StatusNotFound) {
		return body, nil
	}
	return read, err
}

func (h *hub) verifySnapshot(body []byte) (verifiedSnapshot, error) {
	h.verifyMu.Lock()
	defer h.verifyMu.Unlock()
	return parseSnapshot(body, h.c.trustedSigningKeys())
}

func (h *hub) serveSnapshot(w http.ResponseWriter, r *http.Request) {
	body, err := h.snapshot(r.Context(), false)
	sum := sha256.Sum256(body)
	if err == nil {
		// It changes when a newer one is written, so a reader may not keep it.
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("ETag", `"`+hex.EncodeToString(sum[:])+`"`)
		_, _ = w.Write(body)
		return
	}
	h.writeImmutable(w, r, nil, err, nil)
}

// runPrefetch warms the cache with the objects of each new segment, a few at a time, so agents hit the cache.
// A failure here changes nothing: a missing object is read through when an agent asks for it.
func (h *hub) runPrefetch(ctx context.Context) {
	for worker := 0; worker < hubPrefetchWorkers; worker++ {
		go func() {
			for {
				select {
				case <-ctx.Done():
					return
				case digests := <-h.prefetch:
					for _, digest := range digests {
						if ctx.Err() != nil {
							return
						}
						if _, ok := h.cache.get(objectName(digest)); !ok {
							_, _ = h.object(ctx, digest)
						}
					}
				}
			}
		}()
	}
}

// object returns an object from the cache or reads it through from the control plane, checking its digest.
func (h *hub) object(ctx context.Context, digest string) ([]byte, error) {
	if body, ok := h.cache.get(objectName(digest)); ok {
		return body, nil
	}
	return h.readThrough(ctx, "o:"+digest, func() ([]byte, error) {
		fetchContext, cancel := context.WithTimeout(ctx, relayRequestTimeout*2)
		defer cancel()
		response, err := h.upstream.get(fetchContext, "/edge/v1/change-log/objects/"+digest, maxObjectBytes)
		if err != nil {
			return nil, err
		}
		if err := verifyObject(digest, response.Body); err != nil {
			return nil, err
		}
		_ = h.cache.put(objectName(digest), response.Body)
		return response.Body, nil
	})
}

// segment returns a verified segment from the cache, or reads an evicted one through and verifies it again.
func (h *hub) segment(ctx context.Context, first uint64) ([]byte, error) {
	descriptor, ok := h.lookup(first)
	if !ok {
		return nil, errNotCached
	}
	if body, ok := h.cache.get(segmentName(first)); ok {
		return body, nil
	}
	return h.readThrough(ctx, "s:"+strconv.FormatUint(first, 10), func() ([]byte, error) {
		fetchContext, cancel := context.WithTimeout(ctx, relayRequestTimeout*2)
		defer cancel()
		response, err := h.upstream.get(fetchContext, "/edge/v1/change-log/segments/"+strconv.FormatUint(first, 10), maxSegmentBytes)
		if err != nil {
			return nil, err
		}
		segment, err := h.verify(response.Body)
		if err != nil {
			return nil, err
		}
		if segment.segmentRange != descriptor {
			return nil, errors.New("the control plane returned a different segment than the one verified")
		}
		_ = h.cache.put(segmentName(first), response.Body)
		return response.Body, nil
	})
}

var errNotCached = errors.New("not held by this hub")

type flight struct {
	done chan struct{}
	body []byte
	err  error
}

// readThrough coalesces concurrent misses for one key into one upstream request, within a bounded number of
// upstream requests in flight.
func (h *hub) readThrough(ctx context.Context, key string, fetch func() ([]byte, error)) ([]byte, error) {
	created := &flight{done: make(chan struct{})}
	if existing, loaded := h.inflight.LoadOrStore(key, created); loaded {
		other := existing.(*flight)
		select {
		case <-other.done:
			return other.body, other.err
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	defer func() {
		h.inflight.Delete(key)
		close(created.done)
	}()
	select {
	case h.fetchSlots <- struct{}{}:
		defer func() { <-h.fetchSlots }()
	case <-ctx.Done():
		created.err = ctx.Err()
		return nil, created.err
	}
	created.body, created.err = fetch()
	if created.err != nil {
		h.upstreamErrors.Add(1)
	}
	return created.body, created.err
}

func (h *hub) refreshCertificate() error {
	certificate, err := tls.X509KeyPair([]byte(h.c.id.Certificate), []byte(h.c.id.PrivateKey))
	if err != nil {
		return err
	}
	h.certificate.Store(&certificate)
	return nil
}

// internalCipherSuites are the TLS 1.2 suites of the links between this platform's own hosts: forward secrecy and
// authenticated encryption only. TLS 1.3 is chosen whenever both ends offer it; TLS 1.2 is for a network between them that
// mishandles 1.3. docker/nginx/peer-server.conf holds the same list.
var internalCipherSuites = []uint16{
	tls.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256, tls.TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
	tls.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384, tls.TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,
	tls.TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256, tls.TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
}

// refreshTrust applies the identity authorities the control plane named to every new connection. A connection that is
// open keeps the authorities it was checked against until it closes.
func (h *hub) refreshTrust() {
	held := h.c.heldIdentityAuthorities()
	if held == nil || held.Checksum == h.trusted {
		return
	}
	h.roots = held.pool
	configuration := h.tlsConfig()
	configuration.GetConfigForClient = nil
	h.trust.Store(configuration)
	h.trusted = held.Checksum
}

func (h *hub) tlsConfig() *tls.Config {
	return &tls.Config{
		GetConfigForClient: func(*tls.ClientHelloInfo) (*tls.Config, error) { return h.trust.Load(), nil },
		MinVersion:         tls.VersionTLS12, CipherSuites: internalCipherSuites, CurvePreferences: internalGroups(), ClientAuth: tls.RequireAndVerifyClientCert, ClientCAs: h.roots,
		GetCertificate: func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
			if certificate := h.certificate.Load(); certificate != nil {
				return certificate, nil
			}
			return nil, errors.New("hub identity is not loaded")
		},
	}
}

func (h *hub) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /edge/v1/change-log/segments", h.serveList)
	mux.HandleFunc("GET "+snapshotPath, h.serveSnapshot)
	mux.HandleFunc("GET /edge/v1/change-log/segments/{first}", h.serveSegment)
	mux.HandleFunc("GET /edge/v1/change-log/objects/{digest}", h.serveObject)
	mux.HandleFunc("GET /edge/v1/purge-log", h.servePurges)
	return http.MaxBytesHandler(refuseDNSNodes(mux), 4096)
}

// dnsNodeMark is the certificate name control gives a DNS-only node. The identity authority signs hubs' readers and
// DNS nodes alike, and a DNS node only pulls zones: it must not read the change or purge log.
const dnsNodeMark = "urn:cdnfoundry:dns-node"

func refuseDNSNodes(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS != nil {
			for _, certificate := range r.TLS.PeerCertificates {
				for _, name := range certificate.URIs {
					if name.String() == dnsNodeMark {
						http.Error(w, "a DNS node reads no log", http.StatusForbidden)
						return
					}
				}
			}
		}
		next.ServeHTTP(w, r)
	})
}

func queryUint(r *http.Request, name string, fallback uint64) uint64 {
	if value, err := strconv.ParseUint(r.URL.Query().Get(name), 10, 64); err == nil {
		return value
	}
	return fallback
}

// queryBounded reads a small count from the query and never returns more than limit, so a caller cannot ask for an
// unbounded wait or page. It parses at most 31 bits, so the value fits an int on every platform before the limit applies.
func queryBounded(r *http.Request, name string, fallback, limit int) int {
	value, err := strconv.ParseUint(r.URL.Query().Get(name), 10, 31)
	if errors.Is(err, strconv.ErrRange) {
		return limit
	}
	if err != nil {
		return min(fallback, limit)
	}
	if value > uint64(limit) {
		return limit
	}
	return int(value)
}

// serveList answers like the control plane: segments after the caller's sequence, or 304 after a bounded wait.
func (h *hub) serveList(w http.ResponseWriter, r *http.Request) {
	after := queryUint(r, "after", 0)
	wait := queryBounded(r, "wait", 0, relayLongPollWait)
	limit := queryBounded(r, "limit", relayListLimit, relayListLimit)
	segments, changed := h.after(after, limit)
	if len(segments) == 0 && wait > 0 {
		if h.waiters.Add(1) > hubMaxWaiters {
			h.waiters.Add(-1)
			http.Error(w, "too many waiting readers", http.StatusServiceUnavailable)
			return
		}
		timer := time.NewTimer(time.Duration(wait) * time.Second)
		select {
		case <-changed:
		case <-timer.C:
		case <-r.Context().Done():
		}
		timer.Stop()
		h.waiters.Add(-1)
		segments, _ = h.after(after, limit)
	}
	tag := `"` + h.headDigest() + `"`
	w.Header().Set("ETag", tag)
	if len(segments) == 0 {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	position := h.position()
	h.mu.Lock()
	rotation := h.rotation
	h.mu.Unlock()
	body := map[string]any{"data": segments, "head": map[string]any{"last_sequence": position.Sequence, "digest": position.Digest}, "key_rotation": json.RawMessage("null")}
	if rotation != nil {
		body["key_rotation"] = rotation
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(body)
}

func (h *hub) serveSegment(w http.ResponseWriter, r *http.Request) {
	first, err := strconv.ParseUint(r.PathValue("first"), 10, 64)
	if err != nil {
		http.NotFound(w, r)
		return
	}
	body, err := h.segment(r.Context(), first)
	h.writeImmutable(w, r, body, err, func() string { descriptor, _ := h.lookup(first); return descriptor.Digest })
}

func (h *hub) serveObject(w http.ResponseWriter, r *http.Request) {
	digest := r.PathValue("digest")
	if !hexDigest.MatchString(digest) {
		http.NotFound(w, r)
		return
	}
	body, err := h.object(r.Context(), digest)
	h.writeImmutable(w, r, body, err, func() string { return digest })
}

func (h *hub) writeImmutable(w http.ResponseWriter, r *http.Request, body []byte, err error, tag func() string) {
	switch {
	case errors.Is(err, errNotCached):
		http.NotFound(w, r)
		return
	case err != nil:
		var status *httpStatusError
		if errors.As(err, &status) && status.Code == http.StatusNotFound {
			http.NotFound(w, r)
			return
		}
		http.Error(w, "the control region could not be reached", http.StatusServiceUnavailable)
		return
	}
	etag := `"` + tag() + `"`
	w.Header().Set("ETag", etag)
	if r.Header.Get("If-None-Match") == etag {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "private, immutable, max-age=31536000")
	_, _ = w.Write(body)
}

func (h *hub) report() map[string]any {
	bytes, segments, objects := h.cache.stats()
	return map[string]any{"agent_version": version, "verified_sequence": h.position().Sequence, "cache_bytes": bytes,
		"cache_segments": segments, "cache_objects": objects, "upstream_errors": h.upstreamErrors.Load()}
}

func (c *client) hubHeartbeat() error {
	if c.relay == nil {
		return errors.New("not a hub")
	}
	return c.request("POST", "/edge/v1/hub/heartbeat", c.relay.report(), &map[string]any{}, true)
}

// runHub is the hub's main loop. The upstream long poll, the prefetch and the server run on their own; this loop
// keeps the identity fresh and reports to the control plane.
func (c *client) runHub(ctx context.Context) error {
	control := newControlSource(c)
	h, err := newHub(c, control)
	if err != nil {
		return err
	}
	roots, err := c.identityRoots(required("EDGE_IDENTITY_CA_CERTIFICATE"))
	if err != nil {
		return err
	}
	h.roots = roots
	h.control = control
	c.relay = h
	if err := h.refreshCertificate(); err != nil {
		return err
	}
	listener, err := net.Listen("tcp", h.listen)
	if err != nil {
		return err
	}
	server := &http.Server{Handler: h.handler(), TLSConfig: h.tlsConfig(), ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 15 * time.Second,
		WriteTimeout: 60 * time.Second, IdleTimeout: 2 * time.Minute, MaxHeaderBytes: 16 << 10, ErrorLog: nil}
	go func() {
		if err := server.Serve(tls.NewListener(listener, h.tlsConfig())); err != nil && !errors.Is(err, http.ErrServerClosed) {
			fatal(err)
		}
	}()
	go h.followUpstream(ctx)
	go h.followPurges(ctx)
	h.runPrefetch(ctx)
	logger.Info("hub started", "event", "hub_started", "edge_id", c.id.EdgeID, "listen", h.listen, "cache_max_bytes", h.cache.maxBytes, "verified_sequence", h.position().Sequence)
	for {
		touchLiveness(c.dir)
		if err := c.renewIdentityIfDue(time.Now()); err != nil {
			logger.Error("edge identity renewal failed", "event", "edge_identity_renewal_failed", "edge_id", c.id.EdgeID, "error_code", "edge_identity_renewal_failed", "error", err.Error())
		}
		if err := h.refreshCertificate(); err != nil {
			logger.Error("hub identity is unusable", "event", "hub_identity_failed", "edge_id", c.id.EdgeID, "error", err.Error())
		}
		h.verifyMu.Lock()
		c.syncControlAddresses()
		c.syncIdentityAuthorities()
		h.verifyMu.Unlock()
		h.refreshTrust()
		h.control.refresh(c)
		if err := c.hubHeartbeat(); err != nil && !strings.Contains(err.Error(), "context canceled") {
			logger.Warn("hub heartbeat failed", "event", "hub_heartbeat_failed", "edge_id", c.id.EdgeID, "error", err.Error())
		}
		if !sleepContext(ctx, hubHeartbeatEvery) {
			shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			_ = server.Shutdown(shutdown)
			logger.Info("hub stopped", "event", "hub_stopped", "edge_id", c.id.EdgeID)
			return nil
		}
	}
}

// verify and endorse serialize access to the trusted signing keys, which a rotation can change.
func (h *hub) verify(raw []byte) (verifiedSegment, error) {
	h.verifyMu.Lock()
	defer h.verifyMu.Unlock()
	return h.c.verifySegmentSigned(raw)
}

func (h *hub) endorse(publicKey, endorsement string) error {
	h.verifyMu.Lock()
	defer h.verifyMu.Unlock()
	return h.c.noteRotation(publicKey, endorsement)
}
