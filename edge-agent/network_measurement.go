package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// A network measurement looks at one public address from this edge: ping, TCP, path, path MTU, DNS, HTTP and TLS. It runs in the
// origin check worker, which has no inbound network, no secret and no route to a private service. Every check is written here with
// ordinary sockets; no program is started and no privilege is used. The ceilings below are fixed, whatever a task asks for.
const (
	measurementType      = "network_measurement"
	measurementCeiling   = 45 * time.Second
	measurementSlots     = 1
	measurementWaiting   = 8
	measurementWait      = 30 * time.Second
	measurementPings     = 10
	measurementConnects  = 5
	measurementHops      = 30
	measurementHopWait   = time.Second
	measurementPingEvery = 200 * time.Millisecond
	measurementAnswer    = 2 * time.Second
	measurementAddresses = 16
)

type networkMeasurement struct {
	Host    string   `json:"host"`
	Address string   `json:"address"`
	Port    int      `json:"port"`
	Scheme  string   `json:"scheme"`
	Checks  []string `json:"checks"`
}

func runNetworkMeasurement(task edgeTask) map[string]any {
	failed := func(reason string) map[string]any {
		return map[string]any{"status": "failed", "failure_reason": reason}
	}
	if task.Payload.ProbeExpiresAt > 0 && time.Now().Unix() >= task.Payload.ProbeExpiresAt {
		return failed("task_expired")
	}
	if probeAlreadyRun(task.ID, time.Now()) {
		return failed("task_replayed")
	}
	measurement := task.Payload.Measurement
	if measurement == nil || len(measurement.Checks) == 0 || len(measurement.Checks) > 6 || measurement.Port < 1 || measurement.Port > 65535 {
		return failed("invalid_measurement")
	}
	address, err := netip.ParseAddr(measurement.Address)
	if measurement.Address != "" && (err != nil || blockedIP(measurement.Address, task.Payload.Allowlist, task.Payload.BlockedNetworks)) {
		return failed("blocked_destination")
	}
	ctx, cancel := context.WithTimeout(context.Background(), measurementCeiling)
	defer cancel()
	result := map[string]any{"status": "completed"}
	for _, check := range []string{"dns", "ping", "tcp", "trace", "mtu", "http"} {
		if !slices.Contains(measurement.Checks, check) {
			continue
		}
		if check == "dns" {
			if measurement.Host != "" {
				result["dns"] = measureDNS(ctx, measurement.Host, systemResolver())
			}
			continue
		}
		if !address.IsValid() || ctx.Err() != nil {
			result[check] = map[string]any{"state": "not_run"}
			continue
		}
		switch check {
		case "ping":
			result["ping"] = measurePing(ctx, address)
		case "tcp":
			result["tcp"] = measureTCP(ctx, address, measurement.Port)
		case "trace":
			result["trace"] = measurePath(ctx, address)
		case "mtu":
			result["mtu"] = measureMTU(ctx, address)
		case "http":
			result["http"] = measureHTTP(ctx, *measurement, address)
		}
	}
	return result
}

// series is what several attempts of one check say together. The spread is the mean difference between neighbouring answers.
func series(sent int, answers []time.Duration) map[string]any {
	result := map[string]any{"state": "answered", "sent": sent, "received": len(answers)}
	if len(answers) == 0 {
		result["state"] = "no_answer"
		return result
	}
	total, spread := time.Duration(0), time.Duration(0)
	for index, answer := range answers {
		total += answer
		if index > 0 {
			spread += (answer - answers[index-1]).Abs()
		}
	}
	result["min_ms"], result["avg_ms"], result["max_ms"] = milliseconds(slices.Min(answers)), milliseconds(total/time.Duration(len(answers))), milliseconds(slices.Max(answers))
	if len(answers) > 1 {
		result["jitter_ms"] = milliseconds(spread / time.Duration(len(answers)-1))
	}
	return result
}

func milliseconds(value time.Duration) float64 { return float64(value.Microseconds()/10) / 100 }

func measureTCP(ctx context.Context, address netip.Addr, port int) map[string]any {
	answers := []time.Duration{}
	refused := 0
	for range measurementConnects {
		started := time.Now()
		connection, err := (&net.Dialer{Timeout: measurementAnswer}).DialContext(ctx, "tcp", netip.AddrPortFrom(address, uint16(port)).String())
		if err == nil {
			answers = append(answers, time.Since(started))
			_ = connection.Close()
		} else if errors.Is(err, syscall.ECONNREFUSED) {
			refused++
		} else if errors.Is(err, syscall.ENETUNREACH) || errors.Is(err, syscall.EADDRNOTAVAIL) {
			// This edge has no network of that family, which says nothing about the address.
			return map[string]any{"state": "no_route", "port": port}
		}
	}
	result := series(measurementConnects, answers)
	result["port"] = port
	// A refusal is an answer of the host: it is reachable, only nothing listens there.
	if refused > 0 && len(answers) == 0 {
		result["state"] = "refused"
	}
	return result
}

// pingSocket is an unprivileged ICMP echo socket connected to one address. The kernel fills in the identifier and the checksum.
func pingSocket(address netip.Addr) (net.Conn, error) {
	family, protocol := syscall.AF_INET, syscall.IPPROTO_ICMP
	var destination syscall.Sockaddr = &syscall.SockaddrInet4{Addr: address4(address)}
	if address.Is6() {
		family, protocol, destination = syscall.AF_INET6, syscall.IPPROTO_ICMPV6, &syscall.SockaddrInet6{Addr: address.As16()}
	}
	descriptor, err := syscall.Socket(family, syscall.SOCK_DGRAM|syscall.SOCK_NONBLOCK|syscall.SOCK_CLOEXEC, protocol)
	if err != nil {
		return nil, err
	}
	if err = syscall.Connect(descriptor, destination); err != nil {
		_ = syscall.Close(descriptor)
		return nil, err
	}
	file := os.NewFile(uintptr(descriptor), "ping")
	defer file.Close()
	return net.FileConn(file)
}

func address4(address netip.Addr) [4]byte {
	if address.Is4() {
		return address.As4()
	}
	return [4]byte{}
}

// echo sends one echo request of the given number of data bytes and waits for its own answer.
func echo(connection net.Conn, version6 bool, sequence uint16, data int, wait time.Duration) (time.Duration, error) {
	message := make([]byte, 8+data)
	message[0] = 8
	answerType := byte(0)
	if version6 {
		message[0], answerType = 128, 129
	}
	binary.BigEndian.PutUint16(message[6:], sequence)
	started := time.Now()
	_ = connection.SetDeadline(started.Add(wait))
	if _, err := connection.Write(message); err != nil {
		return 0, err
	}
	buffer := make([]byte, 2048)
	for {
		n, err := connection.Read(buffer)
		if err != nil {
			return 0, err
		}
		if n >= 8 && buffer[0] == answerType && binary.BigEndian.Uint16(buffer[6:]) == sequence {
			return time.Since(started), nil
		}
	}
}

func measurePing(ctx context.Context, address netip.Addr) map[string]any {
	connection, err := pingSocket(address)
	if err != nil {
		return map[string]any{"state": socketState(err)}
	}
	defer connection.Close()
	answers := []time.Duration{}
	sent := 0
	for ; sent < measurementPings && ctx.Err() == nil; sent++ {
		if sent == 3 && len(answers) == 0 {
			break
		}
		if answer, err := echo(connection, address.Is6(), uint16(sent+1), 56, measurementAnswer); err == nil {
			answers = append(answers, answer)
		}
		time.Sleep(measurementPingEvery)
	}
	return series(sent, answers)
}

// socketState tells a host that forbids the socket or has no route from an address that does not answer.
func socketState(err error) string {
	switch {
	case errors.Is(err, syscall.EACCES), errors.Is(err, syscall.EPERM), errors.Is(err, syscall.EPROTONOSUPPORT):
		return "not_allowed"
	case errors.Is(err, syscall.ENETUNREACH), errors.Is(err, syscall.EHOSTUNREACH), errors.Is(err, syscall.EADDRNOTAVAIL):
		return "no_route"
	}
	return "error"
}

// Socket options that the syscall package does not name.
const (
	ipMTUDiscover    = 10
	ipv6MTUDiscover  = 23
	pmtuDiscProbe    = 3
	soEEOriginICMP   = 2
	soEEOriginICMPv6 = 3
)

type networkError struct {
	code     uint32
	origin   byte
	kind     byte
	info     uint32
	offender netip.Addr
}

// readNetworkError takes the ICMP error that ended a wait on a socket with IP_RECVERR: who sent it, and what it says.
func readNetworkError(raw syscall.RawConn) (networkError, bool) {
	var found networkError
	ok := false
	control := make([]byte, 512)
	_ = raw.Read(func(descriptor uintptr) bool {
		_, length, _, _, err := syscall.Recvmsg(int(descriptor), make([]byte, 128), control, syscall.MSG_ERRQUEUE|syscall.MSG_DONTWAIT)
		if err != nil {
			return true
		}
		messages, err := syscall.ParseSocketControlMessage(control[:length])
		if err != nil {
			return true
		}
		for _, message := range messages {
			version4 := message.Header.Level == syscall.IPPROTO_IP && message.Header.Type == syscall.IP_RECVERR
			version6 := message.Header.Level == syscall.IPPROTO_IPV6 && message.Header.Type == syscall.IPV6_RECVERR
			if (!version4 && !version6) || len(message.Data) < 16 {
				continue
			}
			data := message.Data
			found = networkError{code: binary.NativeEndian.Uint32(data), origin: data[4], kind: data[5], info: binary.NativeEndian.Uint32(data[8:])}
			// The address of the sender follows as a socket address, when there was a sender.
			if version4 && len(data) >= 24 && binary.NativeEndian.Uint16(data[16:]) == syscall.AF_INET {
				found.offender = netip.AddrFrom4([4]byte(data[20:24]))
			} else if version6 && len(data) >= 40 && binary.NativeEndian.Uint16(data[16:]) == syscall.AF_INET6 {
				found.offender = netip.AddrFrom16([16]byte(data[24:40]))
			}
			ok = true
		}
		return true
	})
	return found, ok
}

type hop struct {
	address netip.Addr
	answer  time.Duration
	reached bool
}

// probeHop sends one small datagram that may cross ttl routers, to a port where nothing listens. The router that drops it answers
// with its own address; the destination answers that the port is closed.
func probeHop(address netip.Addr, ttl, attempt int) hop {
	network := "udp4"
	if address.Is6() {
		network = "udp6"
	}
	connection, err := net.DialUDP(network, nil, net.UDPAddrFromAddrPort(netip.AddrPortFrom(address, uint16(33434+ttl*3+attempt))))
	if err != nil {
		return hop{}
	}
	defer connection.Close()
	raw, err := connection.SyscallConn()
	if err != nil {
		return hop{}
	}
	optionErr := error(nil)
	if err = raw.Control(func(descriptor uintptr) {
		if address.Is6() {
			optionErr = errors.Join(syscall.SetsockoptInt(int(descriptor), syscall.IPPROTO_IPV6, syscall.IPV6_UNICAST_HOPS, ttl), syscall.SetsockoptInt(int(descriptor), syscall.IPPROTO_IPV6, syscall.IPV6_RECVERR, 1))
		} else {
			optionErr = errors.Join(syscall.SetsockoptInt(int(descriptor), syscall.IPPROTO_IP, syscall.IP_TTL, ttl), syscall.SetsockoptInt(int(descriptor), syscall.IPPROTO_IP, syscall.IP_RECVERR, 1))
		}
	}); err != nil || optionErr != nil {
		return hop{}
	}
	started := time.Now()
	_ = connection.SetDeadline(started.Add(measurementHopWait))
	if _, err = connection.Write([]byte("cdnfoundry")); err != nil {
		return hop{}
	}
	if _, err = connection.Read(make([]byte, 512)); err == nil {
		return hop{address: address, answer: time.Since(started), reached: true}
	}
	answer := time.Since(started)
	_ = connection.SetDeadline(time.Now().Add(100 * time.Millisecond))
	message, ok := readNetworkError(raw)
	if !ok || (message.origin != soEEOriginICMP && message.origin != soEEOriginICMPv6) || !message.offender.IsValid() {
		return hop{}
	}
	return hop{address: message.offender, answer: answer, reached: message.offender == address}
}

func measurePath(ctx context.Context, address netip.Addr) map[string]any {
	hops := []map[string]any{}
	reached := false
	const wave = 6
	for first := 1; first <= measurementHops && !reached && ctx.Err() == nil; first += wave {
		type answer struct {
			ttl int
			hop hop
		}
		answers := make(chan answer, wave*2)
		for ttl := first; ttl < first+wave; ttl++ {
			for attempt := range 2 {
				go func() { answers <- answer{ttl, probeHop(address, ttl, attempt)} }()
			}
		}
		found := map[int]hop{}
		for range wave * 2 {
			next := <-answers
			if best, seen := found[next.ttl]; next.hop.address.IsValid() && (!seen || next.hop.answer < best.answer) {
				found[next.ttl] = next.hop
			}
		}
		for ttl := first; ttl < first+wave && !reached; ttl++ {
			row := map[string]any{"ttl": ttl}
			if seen, ok := found[ttl]; ok {
				row["address"], row["ms"] = seen.address.String(), milliseconds(seen.answer)
				reached = seen.reached
			}
			hops = append(hops, row)
		}
	}
	// Routers that stay silent at the end say nothing about the path, so only the first of them is kept.
	for len(hops) > 1 && hops[len(hops)-1]["address"] == nil && hops[len(hops)-2]["address"] == nil {
		hops = hops[:len(hops)-1]
	}
	state := "partial"
	if reached {
		state = "reached"
	} else if len(hops) == 0 || (len(hops) == 1 && hops[0]["address"] == nil) {
		state = "no_answer"
	}
	return map[string]any{"state": state, "hops": hops}
}

// measureMTU sends pings that may not be split, from large to small. The largest answered size is a lower bound that was observed.
func measureMTU(ctx context.Context, address netip.Addr) map[string]any {
	connection, err := pingSocket(address)
	if err != nil {
		return map[string]any{"state": socketState(err)}
	}
	defer connection.Close()
	raw, err := connection.(syscall.Conn).SyscallConn()
	if err != nil {
		return map[string]any{"state": "error"}
	}
	optionErr := error(nil)
	_ = raw.Control(func(descriptor uintptr) {
		if address.Is6() {
			optionErr = syscall.SetsockoptInt(int(descriptor), syscall.IPPROTO_IPV6, ipv6MTUDiscover, pmtuDiscProbe)
		} else {
			optionErr = syscall.SetsockoptInt(int(descriptor), syscall.IPPROTO_IP, ipMTUDiscover, pmtuDiscProbe)
		}
	})
	if optionErr != nil {
		return map[string]any{"state": "not_allowed"}
	}
	header := 28
	if address.Is6() {
		header = 48
	}
	if _, err = echo(connection, address.Is6(), 1, 56, measurementAnswer); err != nil {
		return map[string]any{"state": "no_answer"}
	}
	for index, size := range []int{1500, 1492, 1480, 1460, 1450, 1420, 1400, 1380, 1340, 1280} {
		for attempt := range 2 {
			if ctx.Err() != nil {
				return map[string]any{"state": "no_answer"}
			}
			if _, err = echo(connection, address.Is6(), uint16(10+index*2+attempt), size-header, measurementHopWait); err == nil {
				return map[string]any{"state": "answered", "bytes": size}
			}
		}
	}
	return map[string]any{"state": "below_minimum", "bytes": 1280}
}

func measureHTTP(ctx context.Context, measurement networkMeasurement, address netip.Addr) map[string]any {
	host := first(measurement.Host, address.String())
	started := time.Now()
	connection, err := (&net.Dialer{Timeout: probeConnectCeiling}).DialContext(ctx, "tcp", netip.AddrPortFrom(address, uint16(measurement.Port)).String())
	if err != nil {
		return map[string]any{"state": "connect_failed"}
	}
	defer connection.Close()
	_ = connection.SetDeadline(time.Now().Add(probeTotalCeiling))
	result := map[string]any{"state": "answered", "connect_ms": milliseconds(time.Since(started))}
	stream := connection
	if measurement.Scheme == "https" {
		handshake := time.Now()
		// The chain is checked below, so a bad certificate is reported as what it is instead of as a failed connection.
		secure := tls.Client(connection, &tls.Config{ServerName: measurement.Host, InsecureSkipVerify: true, MinVersion: tls.VersionTLS10, NextProtos: []string{"http/1.1"}})
		if err = secure.HandshakeContext(ctx); err != nil {
			result["state"], result["tls"] = "tls_failed", map[string]any{"state": "handshake_failed"}
			return result
		}
		result["tls"] = describeTLS(secure.ConnectionState(), host, time.Since(handshake))
		stream = secure
	}
	requested := time.Now()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, measurement.Scheme+"://"+hostHeader(host, measurement)+"/", nil)
	if err != nil {
		result["state"] = "invalid_request"
		return result
	}
	request.Header.Set("User-Agent", "CDNFoundry-Measurement")
	transport := &http.Transport{DisableKeepAlives: true, DisableCompression: true, MaxResponseHeaderBytes: 64 * 1024, DialContext: func(context.Context, string, string) (net.Conn, error) { return stream, nil },
		DialTLSContext: func(context.Context, string, string) (net.Conn, error) { return stream, nil }}
	response, err := transport.RoundTrip(request)
	if err != nil {
		result["state"] = "no_response"
		return result
	}
	_ = response.Body.Close()
	result["status_code"], result["first_byte_ms"] = response.StatusCode, milliseconds(time.Since(requested))
	return result
}

func hostHeader(host string, measurement networkMeasurement) string {
	if (measurement.Scheme == "https" && measurement.Port == 443) || (measurement.Scheme == "http" && measurement.Port == 80) {
		if strings.Contains(host, ":") {
			return "[" + host + "]"
		}
		return host
	}
	return net.JoinHostPort(host, strconv.Itoa(measurement.Port))
}

func describeTLS(state tls.ConnectionState, host string, took time.Duration) map[string]any {
	leaf := state.PeerCertificates[0]
	result := map[string]any{"state": "verified", "version": tls.VersionName(state.Version), "handshake_ms": milliseconds(took), "expires_at": leaf.NotAfter.UTC().Format(time.RFC3339), "issuer": truncate(leaf.Issuer.CommonName, 120)}
	intermediates := x509.NewCertPool()
	for _, certificate := range state.PeerCertificates[1:] {
		intermediates.AddCert(certificate)
	}
	_, err := leaf.Verify(x509.VerifyOptions{DNSName: host, Intermediates: intermediates})
	var invalid x509.CertificateInvalidError
	var name x509.HostnameError
	switch {
	case err == nil:
	case errors.As(err, &invalid) && invalid.Reason == x509.Expired:
		result["state"] = "expired"
	case errors.As(err, &name):
		result["state"] = "wrong_name"
	default:
		result["state"] = "not_trusted"
	}
	return result
}

// systemResolver is the resolver this worker uses for everything else.
func systemResolver() string {
	body, _ := os.ReadFile("/etc/resolv.conf")
	for _, line := range strings.Split(string(body), "\n") {
		fields := strings.Fields(line)
		if len(fields) >= 2 && fields[0] == "nameserver" {
			if address, err := netip.ParseAddr(fields[1]); err == nil {
				return netip.AddrPortFrom(address, 53).String()
			}
		}
	}
	return "127.0.0.11:53"
}

var dnsResponseCodes = map[byte]string{0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}

// measureDNS asks the resolver of this edge for both address types. The resolver, not this edge, checks the signatures: the answer says
// whether it did. An answer that arrives only when the check is turned off is one whose signatures are wrong.
func measureDNS(ctx context.Context, host, resolver string) map[string]any {
	started := time.Now()
	addresses, code, validated := []string{}, "", false
	for _, kind := range []uint16{1, 28} {
		answer, err := askResolver(ctx, resolver, host, kind, false)
		if err != nil {
			if code == "" {
				code = "no_answer"
			}
			continue
		}
		if code == "" || code == "no_answer" || answer.code == "NOERROR" {
			code = answer.code
		}
		validated = validated || answer.validated
		addresses = append(addresses, answer.addresses...)
	}
	result := map[string]any{"state": "answered", "code": code, "ms": milliseconds(time.Since(started)), "addresses": addresses[:min(len(addresses), measurementAddresses)], "dnssec": "not_validated"}
	if code != "NOERROR" {
		result["state"] = "failed"
	}
	if validated {
		result["dnssec"] = "validated"
	} else if code == "SERVFAIL" {
		if answer, err := askResolver(ctx, resolver, host, 1, true); err == nil && answer.code == "NOERROR" {
			result["dnssec"] = "invalid"
		}
	}
	return result
}

type resolverAnswer struct {
	code      string
	validated bool
	addresses []string
}

func askResolver(ctx context.Context, resolver, host string, kind uint16, unchecked bool) (resolverAnswer, error) {
	query, id, err := resolverQuery(host, kind, unchecked)
	if err != nil {
		return resolverAnswer{}, err
	}
	for _, network := range []string{"udp", "udp", "tcp"} {
		var connection net.Conn
		if connection, err = (&net.Dialer{Timeout: measurementAnswer}).DialContext(ctx, network, resolver); err != nil {
			continue
		}
		_ = connection.SetDeadline(time.Now().Add(measurementAnswer))
		var body []byte
		if network == "tcp" {
			body, err = exchangeFramed(connection, query)
		} else {
			body = make([]byte, 4096)
			var n int
			if _, err = connection.Write(query); err == nil {
				n, err = connection.Read(body)
			}
			body = body[:n]
		}
		_ = connection.Close()
		if err != nil {
			continue
		}
		answer, truncated, parseErr := parseResolverAnswer(body, id)
		if parseErr != nil {
			err = parseErr
			continue
		}
		if !truncated || network == "tcp" {
			return answer, nil
		}
		err = errors.New("truncated")
	}
	return resolverAnswer{}, err
}

func exchangeFramed(connection net.Conn, query []byte) ([]byte, error) {
	if _, err := connection.Write(append([]byte{byte(len(query) >> 8), byte(len(query))}, query...)); err != nil {
		return nil, err
	}
	var length [2]byte
	if _, err := io.ReadFull(connection, length[:]); err != nil {
		return nil, err
	}
	body := make([]byte, binary.BigEndian.Uint16(length[:]))
	_, err := io.ReadFull(connection, body)
	return body, err
}

// resolverQuery asks for recursion and for DNSSEC (the AD bit and the DO flag); unchecked sets CD, which turns the check off.
func resolverQuery(host string, kind uint16, unchecked bool) ([]byte, uint16, error) {
	var seed [2]byte
	if _, err := rand.Read(seed[:]); err != nil {
		return nil, 0, err
	}
	message := make([]byte, 12, 12+len(host)+17)
	copy(message, seed[:])
	message[2], message[3] = 0x01, 0x20
	if unchecked {
		message[3] = 0x10
	}
	message[5], message[11] = 1, 1
	for _, label := range strings.Split(strings.TrimSuffix(host, "."), ".") {
		if label == "" || len(label) > 63 || len(host) > 253 {
			return nil, 0, errors.New("invalid name")
		}
		message = append(append(message, byte(len(label))), label...)
	}
	message = append(message, 0, byte(kind>>8), byte(kind), 0, 1)
	// The EDNS record: 1232 bytes over UDP, and the DO flag.
	message = append(message, 0, 0, 41, 0x04, 0xd0, 0, 0, 0x80, 0, 0, 0)
	return message, binary.BigEndian.Uint16(seed[:]), nil
}

func parseResolverAnswer(body []byte, id uint16) (resolverAnswer, bool, error) {
	malformed := errors.New("malformed answer")
	if len(body) < 12 || binary.BigEndian.Uint16(body) != id || body[2]&0x80 == 0 {
		return resolverAnswer{}, false, malformed
	}
	code := dnsResponseCodes[body[3]&0x0f]
	answer := resolverAnswer{code: first(code, "OTHER"), validated: body[3]&0x20 != 0, addresses: []string{}}
	if body[2]&0x02 != 0 {
		return answer, true, nil
	}
	offset := 12
	skipName := func() bool {
		for offset < len(body) {
			length := int(body[offset])
			switch {
			case length == 0:
				offset++
				return true
			case length&0xc0 == 0xc0:
				offset += 2
				return offset <= len(body)
			case length&0xc0 != 0:
				return false
			}
			offset += length + 1
		}
		return false
	}
	for range binary.BigEndian.Uint16(body[4:]) {
		if !skipName() {
			return resolverAnswer{}, false, malformed
		}
		offset += 4
	}
	for range binary.BigEndian.Uint16(body[6:]) {
		if !skipName() || offset+10 > len(body) {
			return resolverAnswer{}, false, malformed
		}
		kind, length := binary.BigEndian.Uint16(body[offset:]), int(binary.BigEndian.Uint16(body[offset+8:]))
		offset += 10
		if offset+length > len(body) {
			return resolverAnswer{}, false, malformed
		}
		if (kind == 1 && length == 4) || (kind == 28 && length == 16) {
			if address, ok := netip.AddrFromSlice(body[offset : offset+length]); ok && len(answer.addresses) < measurementAddresses {
				answer.addresses = append(answer.addresses, address.String())
			}
		}
		offset += length
	}
	return answer, false, nil
}

// runMeasurementTask hands a measurement to the worker beside the synchronization loop: it can take most of a minute, and nothing
// that serves waits for it. The control plane issues a task once and closes it after its deadline, so a lost answer needs no retry.
func (c *client) runMeasurementTask(task edgeTask) {
	result := forwardMeasurement(env("EDGE_PROBE_SOCKET", ""), task)
	status := "succeeded"
	if result["status"] != "completed" {
		status = "failed"
	}
	if err := c.request("POST", "/edge/v1/tasks/"+task.ID+"/result", map[string]any{"status": status, "result": result}, &map[string]any{}, true); err != nil {
		logger.Warn("network measurement not delivered", "event", "network_measurement_undelivered", "task_id", task.ID, "edge_id", c.id.EdgeID, "error", err.Error())
	}
}

func forwardMeasurement(socket string, task edgeTask) map[string]any {
	failed := func(reason string) map[string]any {
		return map[string]any{"status": "failed", "failure_reason": reason}
	}
	body, err := json.Marshal(task)
	if err != nil || len(body) > probeWorkerTaskBytes || socket == "" {
		return failed("worker_unavailable")
	}
	response, err := unixClient(socket, measurementWait+measurementCeiling+15*time.Second).Post("http://worker/measure", "application/json", bytes.NewReader(body))
	if err != nil {
		return failed("worker_unavailable")
	}
	defer response.Body.Close()
	if response.StatusCode == http.StatusTooManyRequests {
		return failed("worker_busy")
	}
	var result map[string]any
	if response.StatusCode != http.StatusOK || json.NewDecoder(io.LimitReader(response.Body, 64*1024)).Decode(&result) != nil || result == nil {
		return failed("worker_unavailable")
	}
	return result
}

func (w *probeWorker) measure(response http.ResponseWriter, request *http.Request) {
	if request.Method != http.MethodPost {
		http.Error(response, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var task edgeTask
	if err := json.NewDecoder(io.LimitReader(request.Body, probeWorkerTaskBytes)).Decode(&task); err != nil || task.Type != measurementType {
		http.Error(response, "not a network measurement", http.StatusBadRequest)
		return
	}
	// One measurement runs at a time and never takes a slot of an origin check. A few more wait, for a bounded time.
	select {
	case w.queued <- struct{}{}:
	default:
		http.Error(response, "worker busy", http.StatusTooManyRequests)
		return
	}
	defer func() { <-w.queued }()
	select {
	case w.measurements <- struct{}{}:
	case <-time.After(measurementWait):
		http.Error(response, "worker busy", http.StatusTooManyRequests)
		return
	case <-request.Context().Done():
		return
	}
	defer func() { <-w.measurements }()
	response.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(response).Encode(w.runMeasurement(task))
}
