package main

import (
	"context"
	"encoding/binary"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"strconv"
	"testing"
	"time"
)

func measurementTask(id, address string, checks ...string) edgeTask {
	task := edgeTask{ID: id, Type: measurementType}
	task.Payload.Measurement = &networkMeasurement{Address: address, Port: 443, Scheme: "https", Checks: checks}
	return task
}

func TestMeasurementRefusesAnAddressThatIsNotPublic(t *testing.T) {
	for index, address := range []string{"127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "224.0.0.1", "not-an-address"} {
		result := runNetworkMeasurement(measurementTask("blocked-"+strconv.Itoa(index), address, "ping"))
		if result["failure_reason"] != "blocked_destination" || result["ping"] != nil {
			t.Errorf("%s: %v", address, result)
		}
	}
	task := measurementTask("platform", "8.8.8.8", "ping")
	task.Payload.BlockedNetworks = []string{"8.8.8.0/24"}
	if result := runNetworkMeasurement(task); result["failure_reason"] != "blocked_destination" {
		t.Errorf("an address of the platform was measured: %v", result)
	}
}

func TestMeasurementRunsOnceAndNotAfterItsDeadline(t *testing.T) {
	late := measurementTask("late", "8.8.8.8", "ping")
	late.Payload.ProbeExpiresAt = time.Now().Add(-time.Second).Unix()
	if result := runNetworkMeasurement(late); result["failure_reason"] != "task_expired" {
		t.Fatal(result)
	}
	once := measurementTask("once", "", "http")
	if result := runNetworkMeasurement(once); result["status"] != "completed" || result["http"].(map[string]any)["state"] != "not_run" {
		t.Fatal(result)
	}
	if result := runNetworkMeasurement(once); result["failure_reason"] != "task_replayed" {
		t.Fatal(result)
	}
}

func TestPingPathAndMTUOverLoopback(t *testing.T) {
	loopback := netip.MustParseAddr("127.0.0.1")
	if ping := measurePing(context.Background(), loopback); ping["state"] == "not_allowed" {
		t.Skip("this host allows no ping socket")
	} else if ping["state"] != "answered" || ping["received"] != measurementPings || ping["avg_ms"] == nil || ping["jitter_ms"] == nil {
		t.Fatal(ping)
	}
	path := measurePath(context.Background(), loopback)
	hops := path["hops"].([]map[string]any)
	if path["state"] != "reached" || len(hops) != 1 || hops[0]["address"] != "127.0.0.1" {
		t.Fatal(path)
	}
	if mtu := measureMTU(context.Background(), loopback); mtu["state"] != "answered" || mtu["bytes"] != 1500 {
		t.Fatal(mtu)
	}
}

func TestTCPTellsARefusalFromSilence(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := listener.Addr().(*net.TCPAddr).AddrPort()
	if result := measureTCP(context.Background(), address.Addr(), int(address.Port())); result["state"] != "answered" || result["received"] != measurementConnects {
		t.Fatal(result)
	}
	_ = listener.Close()
	if result := measureTCP(context.Background(), address.Addr(), int(address.Port())); result["state"] != "refused" || result["received"] != 0 {
		t.Fatal(result)
	}
}

func TestHTTPReportsTheCertificateAndTheAnswerApart(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(response http.ResponseWriter, _ *http.Request) { response.WriteHeader(http.StatusTeapot) }))
	defer server.Close()
	target, _ := url.Parse(server.URL)
	address := netip.MustParseAddrPort(target.Host)
	result := measureHTTP(context.Background(), networkMeasurement{Host: "example.com", Port: int(address.Port()), Scheme: "https"}, address.Addr())
	secure := result["tls"].(map[string]any)
	// TCP and TLS worked and the server answered; only the certificate is not one a visitor would trust.
	if result["status_code"] != http.StatusTeapot || secure["state"] != "not_trusted" || secure["version"] != "TLS 1.3" || result["connect_ms"] == nil {
		t.Fatal(result)
	}
	plain, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer plain.Close()
	go func() {
		for {
			connection, err := plain.Accept()
			if err != nil {
				return
			}
			_, _ = connection.Write([]byte("not tls"))
			_ = connection.Close()
		}
	}()
	address = plain.Addr().(*net.TCPAddr).AddrPort()
	result = measureHTTP(context.Background(), networkMeasurement{Host: "example.com", Port: int(address.Port()), Scheme: "https"}, address.Addr())
	if result["state"] != "tls_failed" || result["connect_ms"] == nil {
		t.Fatal(result)
	}
}

// resolverStandIn answers one address, and with a wrong signature it answers only when the check is turned off, as a resolver does.
func resolverStandIn(t *testing.T, validated, badSignature bool) string {
	connection, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = connection.Close() })
	go func() {
		buffer := make([]byte, 1500)
		for {
			n, client, err := connection.ReadFrom(buffer)
			if err != nil {
				return
			}
			end := 12
			for buffer[end] != 0 {
				end += int(buffer[end]) + 1
			}
			end += 5
			kind := binary.BigEndian.Uint16(buffer[end-4:])
			answer := append([]byte{}, buffer[:end]...)
			answer[2], answer[3], answer[11] = 0x81, 0x80, 0
			if validated {
				answer[3] |= 0x20
			}
			if badSignature && n > 3 && buffer[3]&0x10 == 0 {
				answer[3] |= 2
			} else if kind == 1 {
				answer[7] = 1
				answer = append(answer, 0xc0, 12, 0, 1, 0, 1, 0, 0, 0, 60, 0, 4, 9, 9, 9, 9)
			}
			_, _ = connection.WriteTo(answer, client)
		}
	}()
	return connection.LocalAddr().String()
}

func TestDNSReportsWhatTheResolverSaidAboutSignatures(t *testing.T) {
	for _, test := range []struct {
		validated, bad      bool
		state, code, dnssec string
		addresses           int
	}{{false, false, "answered", "NOERROR", "not_validated", 1}, {true, false, "answered", "NOERROR", "validated", 1}, {false, true, "failed", "SERVFAIL", "invalid", 0}} {
		result := measureDNS(context.Background(), "www.example.com", resolverStandIn(t, test.validated, test.bad))
		if result["state"] != test.state || result["code"] != test.code || result["dnssec"] != test.dnssec || len(result["addresses"].([]string)) != test.addresses {
			t.Errorf("%+v: %v", test, result)
		}
	}
}

func TestAMalformedDNSAnswerIsRefused(t *testing.T) {
	valid := []byte{0, 7, 0x81, 0x80, 0, 1, 0, 1, 0, 0, 0, 0, 1, 'a', 0, 0, 1, 0, 1, 0xc0, 12, 0, 1, 0, 1, 0, 0, 0, 60, 0, 4, 9, 9, 9, 9}
	if answer, _, err := parseResolverAnswer(valid, 7); err != nil || len(answer.addresses) != 1 {
		t.Fatal(answer, err)
	}
	for length := range valid {
		// Every shortened answer is an error or has fewer records; none may crash the worker.
		if answer, _, err := parseResolverAnswer(valid[:length], 7); err == nil && len(answer.addresses) != 0 {
			t.Fatalf("%d bytes gave %v", length, answer)
		}
	}
}

func FuzzResolverAnswer(f *testing.F) {
	f.Add([]byte{0, 7, 0x81, 0x80, 0, 1, 0, 1, 0, 0, 0, 0, 1, 'a', 0, 0, 1, 0, 1, 0xc0, 12, 0, 1, 0, 1, 0, 0, 0, 60, 0, 4, 9, 9, 9, 9})
	f.Fuzz(func(_ *testing.T, body []byte) { _, _, _ = parseResolverAnswer(body, 7) })
}

func TestTheWorkerRunsMeasurementsBesideOriginChecks(t *testing.T) {
	worker := newProbeWorker()
	started, release := make(chan struct{}), make(chan struct{})
	worker.runMeasurement = func(edgeTask) map[string]any {
		started <- struct{}{}
		<-release
		return map[string]any{"status": "completed"}
	}
	worker.run = func(edgeTask) map[string]any { return map[string]any{"status": "healthy"} }
	socket := t.TempDir() + "/probe.sock"
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: worker.handler()}
	defer server.Close()
	go func() { _ = server.Serve(listener) }()
	done := make(chan map[string]any)
	go func() { done <- forwardMeasurement(socket, measurementTask("m", "8.8.8.8", "ping")) }()
	<-started
	if result := forwardToProbeWorker(socket, edgeTask{ID: "o", Type: "origin_test"}); result["status"] != "healthy" {
		t.Fatal(result)
	}
	// Neither door takes the work of the other.
	if result := forwardMeasurement(socket, edgeTask{ID: "x", Type: "origin_test"}); result["failure_reason"] != "worker_unavailable" {
		t.Fatal(result)
	}
	close(release)
	if result := <-done; result["status"] != "completed" {
		t.Fatal(result)
	}
	if status := readProbeWorkerStatus(socket); !status.Measures {
		t.Fatal(status)
	}
}
