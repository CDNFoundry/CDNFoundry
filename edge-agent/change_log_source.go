package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

// A relaySource is somewhere the change log can be read: a regional hub or the control region. Both answer the
// same three requests, and both answer with data that is signed, so the reader never trusts the source.
type relaySource interface {
	name() string
	// get fetches one path. A 304 returns status 304 and no body; any other non-2xx status is an error.
	get(ctx context.Context, path string, limit int64) (relayResponse, error)
}

type relayResponse struct {
	Status int
	Header http.Header
	Body   []byte
}

type segmentList struct {
	Data []segmentRange `json:"data"`
	Head *struct {
		LastSequence uint64 `json:"last_sequence"`
		Digest       string `json:"digest"`
	} `json:"head"`
	KeyRotation *struct {
		PublicKey   string `json:"public_key"`
		Endorsement string `json:"endorsement"`
	} `json:"key_rotation"`
}

const (
	relayRequestTimeout = 10 * time.Second
	// A long poll is held open by the server for at most this long, so its client timeout must exceed it.
	relayLongPollWait    = 20
	relayLongPollTimeout = 35 * time.Second
	relayListLimit       = 50
	maxListBytes         = 1 << 20
	maxObjectBytes       = 4 << 20
)

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// controlSource reads through the same control addresses, standby handling and epoch rules as every other
// control request. It works on its own copy of the client, so a hub's long polls and fetches never share
// mutable routing state with the loop that sends its heartbeat; its own state is guarded by one mutex.
type controlSource struct {
	mu sync.Mutex
	c  *client
}

func newControlSource(from *client) *controlSource {
	s := &controlSource{}
	s.refresh(from)
	return s
}

// refresh adopts the current identity, transport and control address list of the owning client.
func (s *controlSource) refresh(from *client) {
	from.loadControlState()
	clone := client{base: from.base, dir: from.dir, id: from.id, seedAddresses: from.seedAddresses, controlRoute: from.controlRoute, controlLoaded: true, lifetime: from.lifetime}
	httpCopy := *from.http
	if transport, ok := from.http.Transport.(*http.Transport); ok {
		httpCopy.Transport = transport.Clone()
	}
	clone.http = &httpCopy
	s.mu.Lock()
	previous := s.c
	if previous != nil && previous.controlRoute.Epoch > clone.controlRoute.Epoch {
		clone.controlRoute.Epoch = previous.controlRoute.Epoch
	}
	s.c = &clone
	s.mu.Unlock()
	if previous != nil {
		if transport, ok := previous.http.Transport.(*http.Transport); ok {
			transport.CloseIdleConnections()
		}
	}
}

func (s *controlSource) name() string { return "control" }

func (s *controlSource) get(ctx context.Context, path string, limit int64) (relayResponse, error) {
	s.mu.Lock()
	c := s.c
	candidates := c.controlCandidates()
	s.mu.Unlock()
	control := *c.http
	control.Timeout = 0
	control.CheckRedirect = func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }
	var failure error
	for _, address := range candidates {
		attempt := ctx
		if address != "" {
			attempt = context.WithValue(ctx, dialOverrideKey{}, address)
		}
		response, err := doRelayGet(attempt, &control, c.base+path, limit, func(res *http.Response) error {
			s.mu.Lock()
			defer s.mu.Unlock()
			return c.controlResponseVerdict(res)
		})
		if err == nil {
			s.mu.Lock()
			c.noteControlAddressWorked(address)
			s.mu.Unlock()
			return response, nil
		}
		var status *httpStatusError
		if errors.As(err, &status) && status.Code < 500 {
			s.mu.Lock()
			c.noteControlAddressWorked(address)
			s.mu.Unlock()
			return relayResponse{}, err
		}
		failure = err
		// A pooled connection to a node that just failed must not carry the next attempt.
		if transport, ok := c.http.Transport.(*http.Transport); ok {
			transport.CloseIdleConnections()
		}
	}
	return relayResponse{}, failure
}

// hubSource reads from one regional hub over mutual TLS. The hub proves its identity with an edge identity
// certificate whose common name is the hub's edge ID, so a certificate of any other host is refused.
type hubSource struct {
	ID, URL string
	client  *http.Client
	// fingerprint is the agent certificate the client was built with; a renewed certificate rebuilds it.
	fingerprint string
}

func (s *hubSource) name() string { return "hub " + s.ID }

func (s *hubSource) get(ctx context.Context, path string, limit int64) (relayResponse, error) {
	return doRelayGet(ctx, s.client, s.URL+path, limit, nil)
}

func doRelayGet(ctx context.Context, client *http.Client, target string, limit int64, verdict func(*http.Response) error) (relayResponse, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return relayResponse{}, err
	}
	res, err := client.Do(request)
	if err != nil {
		return relayResponse{}, err
	}
	defer res.Body.Close()
	if verdict != nil {
		if err := verdict(res); err != nil {
			return relayResponse{}, &httpStatusError{Status: res.Status, Code: max(res.StatusCode, 503), Body: err.Error()}
		}
	}
	if res.StatusCode == http.StatusNotModified {
		return relayResponse{Status: res.StatusCode, Header: res.Header}, nil
	}
	if res.StatusCode < 200 || res.StatusCode >= 300 {
		b, _ := io.ReadAll(io.LimitReader(res.Body, 4096))
		return relayResponse{}, &httpStatusError{Status: res.Status, Code: res.StatusCode, Body: string(b)}
	}
	body, err := io.ReadAll(io.LimitReader(res.Body, limit+1))
	if err != nil {
		return relayResponse{}, err
	}
	if int64(len(body)) > limit {
		return relayResponse{}, errors.New("response exceeds its size bound")
	}
	return relayResponse{Status: res.StatusCode, Header: res.Header, Body: body}, nil
}

// parseHubs reads `EDGE_HUBS`: at most two `<hub edge id>=<https url>` entries, in the order they are tried.
func parseHubs(spec string) ([]hubEndpoint, error) {
	var hubs []hubEndpoint
	seen := map[string]bool{}
	for _, item := range splitNonempty(spec) {
		id, address, found := strings.Cut(item, "=")
		parsed, err := url.Parse(address)
		if !found || !uuidPattern.MatchString(strings.ToLower(id)) || err != nil || parsed.Scheme != "https" || parsed.Hostname() == "" ||
			parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" || (parsed.Path != "" && parsed.Path != "/") {
			return nil, fmt.Errorf("EDGE_HUBS entry %q must be <hub edge id>=https://host[:port]", id)
		}
		id = strings.ToLower(id)
		if seen[id] {
			return nil, errors.New("EDGE_HUBS lists a hub twice")
		}
		seen[id] = true
		hubs = append(hubs, hubEndpoint{ID: id, URL: "https://" + parsed.Host})
	}
	if len(hubs) > 2 {
		return nil, errors.New("EDGE_HUBS lists at most two hubs")
	}
	return hubs, nil
}

type hubEndpoint struct{ ID, URL string }

func loadIdentityCA(path string) (*x509.CertPool, error) {
	pemBytes, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pemBytes) {
		return nil, errors.New("EDGE_IDENTITY_CA_CERTIFICATE contains no certificates")
	}
	return pool, nil
}

// hubClientFor builds a client that presents this host's identity and accepts only the named hub. The hub's
// certificate comes from the edge identity authority, which issues client-auth certificates only, so it is
// checked for that usage and for the hub's edge ID, not as an ordinary server certificate.
func hubClientFor(hub hubEndpoint, identity tls.Certificate, roots *x509.CertPool) *http.Client {
	transport := &http.Transport{
		TLSClientConfig: &tls.Config{
			MinVersion:         tls.VersionTLS12,
			CipherSuites:       internalCipherSuites,
			CurvePreferences:   internalGroups(),
			Certificates:       []tls.Certificate{identity},
			InsecureSkipVerify: true, // replaced by VerifyPeerCertificate below
			VerifyPeerCertificate: func(raw [][]byte, _ [][]*x509.Certificate) error {
				return verifyHubCertificate(raw, hub.ID, roots, time.Now())
			},
		},
		MaxIdleConnsPerHost: 2, IdleConnTimeout: 90 * time.Second, TLSHandshakeTimeout: 5 * time.Second,
		DialContext: (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
	}
	return &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func verifyHubCertificate(raw [][]byte, hubID string, roots *x509.CertPool, now time.Time) error {
	if len(raw) == 0 {
		return errors.New("hub presented no certificate")
	}
	leaf, err := x509.ParseCertificate(raw[0])
	if err != nil {
		return err
	}
	intermediates := x509.NewCertPool()
	for _, der := range raw[1:] {
		if certificate, err := x509.ParseCertificate(der); err == nil {
			intermediates.AddCert(certificate)
		}
	}
	if _, err := leaf.Verify(x509.VerifyOptions{Roots: roots, Intermediates: intermediates, CurrentTime: now, KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}}); err != nil {
		return err
	}
	if !strings.EqualFold(leaf.Subject.CommonName, hubID) {
		return errors.New("the certificate is not the configured hub's identity")
	}
	return nil
}

func formatListPath(after uint64, wait int) string {
	return "/edge/v1/change-log/segments?after=" + strconv.FormatUint(after, 10) + "&wait=" + strconv.Itoa(wait) + "&limit=" + strconv.Itoa(relayListLimit)
}
