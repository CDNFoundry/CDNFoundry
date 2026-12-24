package main

import (
	"fmt"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	maxAllowed    = 1024
	maxInterfaces = 8
	minRate       = 10
	maxRate       = 10_000_000
	maxConfirm    = 3600
)

type config struct {
	Object       string
	StateDir     string
	MetricsDir   string
	Interfaces   []string // empty: the interfaces that carry the default routes
	Allow        []netip.Prefix
	SynPerSecond uint64
	UDPPerSecond uint64
	Confirm      time.Duration // 0: the filter stays without a confirmation
}

func list(value string) []string {
	return strings.FieldsFunc(value, func(r rune) bool { return r == ',' || r == ' ' })
}

func number(name string, fallback, low, high uint64) (uint64, error) {
	raw := os.Getenv(name)
	if raw == "" {
		return fallback, nil
	}
	value, err := strconv.ParseUint(raw, 10, 32)
	if err != nil || value < low || value > high {
		return 0, fmt.Errorf("%s must be a number from %d to %d", name, low, high)
	}
	return value, nil
}

func env(name, fallback string) string {
	if value := os.Getenv(name); value != "" {
		return value
	}
	return fallback
}

func loadConfig() (config, error) {
	cfg := config{
		Object:     env("PACKET_FILTER_OBJECT", "/usr/lib/cdnfoundry/packet-filter.o"),
		StateDir:   env("PACKET_FILTER_STATE_DIR", "/var/lib/cdnfoundry/packet-filter"),
		MetricsDir: env("PACKET_FILTER_METRICS_DIR", "/var/lib/cdnfoundry/packet-filter-metrics"),
		Interfaces: list(os.Getenv("PACKET_FILTER_INTERFACES")),
	}
	if len(cfg.Interfaces) > maxInterfaces {
		return cfg, fmt.Errorf("PACKET_FILTER_INTERFACES holds more than %d interfaces", maxInterfaces)
	}
	for _, item := range list(os.Getenv("PACKET_FILTER_ALLOW")) {
		prefix, err := netip.ParsePrefix(item)
		if err != nil {
			address, addressErr := netip.ParseAddr(item)
			if addressErr != nil {
				return cfg, fmt.Errorf("PACKET_FILTER_ALLOW has an invalid network %q", item)
			}
			prefix = netip.PrefixFrom(address, address.BitLen())
		}
		if prefix.Bits() == 0 {
			return cfg, fmt.Errorf("PACKET_FILTER_ALLOW must not contain %q: it would turn the filter off", item)
		}
		cfg.Allow = append(cfg.Allow, prefix.Masked())
	}
	if len(cfg.Allow) > maxAllowed {
		return cfg, fmt.Errorf("PACKET_FILTER_ALLOW holds more than %d networks", maxAllowed)
	}
	var err error
	if cfg.SynPerSecond, err = number("PACKET_FILTER_SYN_PER_SECOND", 1000, minRate, maxRate); err != nil {
		return cfg, err
	}
	if cfg.UDPPerSecond, err = number("PACKET_FILTER_UDP_PER_SECOND", 10000, minRate, maxRate); err != nil {
		return cfg, err
	}
	confirm, err := number("PACKET_FILTER_CONFIRM_SECONDS", 0, 0, maxConfirm)
	cfg.Confirm = time.Duration(confirm) * time.Second
	return cfg, err
}
