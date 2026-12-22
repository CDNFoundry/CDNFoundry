package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// The order of the program's verdict counters.
var verdicts = [...]struct{ result, reason string }{
	{"passed", "none"}, {"passed", "allowed"}, {"dropped", "malformed"}, {"dropped", "syn_rate"}, {"dropped", "udp_rate"},
}

var families = [...]string{"ipv4", "ipv6"}

type attachment struct {
	Name string `json:"name"`
	Mode string `json:"mode"` // "driver" or "generic"
}

type status struct {
	Attached   bool              `json:"attached"`
	Confirmed  bool              `json:"confirmed"`
	Reason     string            `json:"reason,omitempty"`
	Interfaces []attachment      `json:"interfaces,omitempty"`
	Packets    map[string]uint64 `json:"packets,omitempty"` // "family/result/reason"
	Updated    time.Time         `json:"updated"`
}

// metrics renders the node exporter textfile. Labels have a fixed, small set of values.
func metrics(s status) string {
	var b strings.Builder
	bit := func(value bool) int {
		if value {
			return 1
		}
		return 0
	}
	generic := false
	for _, a := range s.Interfaces {
		generic = generic || a.Mode == "generic"
	}
	fmt.Fprintf(&b, "# HELP cdnf_packet_filter_attached 1 while the packet filter is attached.\n# TYPE cdnf_packet_filter_attached gauge\ncdnf_packet_filter_attached %d\n", bit(s.Attached))
	fmt.Fprintf(&b, "# HELP cdnf_packet_filter_generic_mode 1 while the filter runs in the slower generic mode.\n# TYPE cdnf_packet_filter_generic_mode gauge\ncdnf_packet_filter_generic_mode %d\n", bit(generic))
	b.WriteString("# HELP cdnf_packet_filter_packets_total Packets the filter passed or dropped.\n# TYPE cdnf_packet_filter_packets_total counter\n")
	for _, family := range families {
		for _, v := range verdicts {
			fmt.Fprintf(&b, "cdnf_packet_filter_packets_total{family=%q,result=%q,reason=%q} %d\n", family, v.result, v.reason, s.Packets[family+"/"+v.result+"/"+v.reason])
		}
	}
	return b.String()
}

// replace writes a file so a reader sees the old or the new content, never a part of it.
func replace(path, content string) error {
	temporary := path + ".next"
	if err := os.WriteFile(temporary, []byte(content), 0o644); err != nil {
		return err
	}
	return os.Rename(temporary, path)
}

func publish(cfg config, s status) error {
	encoded, err := json.Marshal(s)
	if err != nil {
		return err
	}
	if err := replace(filepath.Join(cfg.StateDir, "status.json"), string(encoded)+"\n"); err != nil {
		return err
	}
	return replace(filepath.Join(cfg.MetricsDir, "cdnfoundry_packet_filter.prom"), metrics(s))
}

func readStatus(cfg config) (status, error) {
	var s status
	raw, err := os.ReadFile(filepath.Join(cfg.StateDir, "status.json"))
	if err != nil {
		return s, err
	}
	return s, json.Unmarshal(raw, &s)
}
