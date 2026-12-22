package main

import (
	"context"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestConfigIsBoundedAndRefusesAnOpenAllowList(t *testing.T) {
	t.Setenv("PACKET_FILTER_ALLOW", "192.0.2.10, 198.51.100.0/24,2001:db8::1")
	cfg, err := loadConfig()
	if err != nil || len(cfg.Allow) != 3 || cfg.Allow[0].String() != "192.0.2.10/32" || cfg.SynPerSecond != 1000 || cfg.UDPPerSecond != 10000 || cfg.Confirm != 0 {
		t.Fatalf("unexpected config %+v: %v", cfg, err)
	}
	for name, value := range map[string]string{
		"PACKET_FILTER_ALLOW": "0.0.0.0/0", "PACKET_FILTER_SYN_PER_SECOND": "0", "PACKET_FILTER_UDP_PER_SECOND": "many",
		"PACKET_FILTER_CONFIRM_SECONDS": "86400", "PACKET_FILTER_INTERFACES": "a b c d e f g h i",
	} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(name, value)
			if _, err := loadConfig(); err == nil {
				t.Fatalf("%s=%q was accepted", name, value)
			}
		})
	}
}

func TestDefaultRouteInterfacesExcludeBridges(t *testing.T) {
	v4 := "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n" +
		"eth0\t00000000\t010200C0\t0003\t0\t0\t0\t00000000\n" +
		"docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"
	if got := defaultRouteInterfaces(strings.NewReader(v4), false); len(got) != 1 || got[0] != "eth0" {
		t.Fatalf("IPv4: %v", got)
	}
	zero := strings.Repeat("0", 32)
	v6 := zero + " 00 " + zero + " 00 20010db8000000000000000000000001 00000400 00000001 00000000 00000003 eth1\n" +
		zero + " 00 " + zero + " 00 " + zero + " ffffffff 00000001 00000000 00200200 lo\n" +
		"fe800000000000000000000000000000 40 " + zero + " 00 " + zero + " 00000100 00000001 00000000 00000001 br-1\n"
	if got := defaultRouteInterfaces(strings.NewReader(v6), true); len(got) != 1 || got[0] != "eth1" {
		t.Fatalf("IPv6: %v", got)
	}
}

func TestMetricsHaveFixedLabels(t *testing.T) {
	text := metrics(status{Attached: true, Interfaces: []attachment{{"eth0", "generic"}}, Packets: map[string]uint64{"ipv6/dropped/syn_rate": 7}})
	for _, want := range []string{
		"cdnf_packet_filter_attached 1\n", "cdnf_packet_filter_generic_mode 1\n",
		`cdnf_packet_filter_packets_total{family="ipv6",result="dropped",reason="syn_rate"} 7`,
		`cdnf_packet_filter_packets_total{family="ipv4",result="passed",reason="none"} 0`,
	} {
		if !strings.Contains(text, want) {
			t.Fatalf("missing %q in\n%s", want, text)
		}
	}
	if n := strings.Count(text, "cdnf_packet_filter_packets_total{"); n != len(families)*len(verdicts) {
		t.Fatalf("%d series", n)
	}
}

func TestAProgramThatCannotLoadLeavesTheLoaderReportingWithoutAFilter(t *testing.T) {
	dir := t.TempDir()
	cfg := config{Object: filepath.Join(dir, "missing.o"), StateDir: dir, MetricsDir: dir, Interfaces: []string{"lo"}, SynPerSecond: 100, UDPPerSecond: 100}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- run(ctx, cfg, nil) }()
	var seen status
	for range 50 {
		if s, err := readStatus(cfg); err == nil && s.Reason != "" && s.Reason != "stopped" {
			seen = s
			break
		}
		time.Sleep(time.Millisecond)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if seen.Attached || !strings.Contains(seen.Reason, "read the program") {
		t.Fatalf("unexpected status %+v", seen)
	}
	raw, err := os.ReadFile(filepath.Join(dir, "cdnfoundry_packet_filter.prom"))
	if err != nil || !strings.Contains(string(raw), "cdnf_packet_filter_attached 0\n") {
		t.Fatalf("metrics: %s %v", raw, err)
	}
}

func TestConfirmationIsAFileTheOperatorCanWithdraw(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PACKET_FILTER_STATE_DIR", dir)
	cfg, _ := loadConfig()
	for _, step := range []struct {
		command string
		want    bool
	}{{"confirm", true}, {"unconfirm", false}, {"unconfirm", false}} {
		if err := command(step.command); err != nil || confirmed(cfg) != step.want {
			t.Fatalf("%s: confirmed=%v err=%v", step.command, confirmed(cfg), err)
		}
	}
	if err := command("remove-everything"); err == nil {
		t.Fatal("an unknown command succeeded")
	}
}

func TestSampleFramesCarryTheRequestedPacket(t *testing.T) {
	for _, source := range []string{"198.51.100.7", "2001:db8:ffff::7"} {
		f := frame(netip.MustParseAddr(source), 6, 443, tcpSYN)
		if len(f) < 60 {
			t.Fatalf("%s: short frame", source)
		}
	}
}
