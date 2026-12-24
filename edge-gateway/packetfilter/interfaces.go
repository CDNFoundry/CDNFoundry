package main

import (
	"bufio"
	"io"
	"slices"
	"strings"
)

// defaultRouteInterfaces reads /proc/net/route (ipv6 false) or /proc/net/ipv6_route and returns the interfaces that
// carry a default route. Container bridges and pairs never carry one on a host.
func defaultRouteInterfaces(table io.Reader, ipv6 bool) []string {
	var found []string
	lines := bufio.NewScanner(table)
	for lines.Scan() {
		f := strings.Fields(lines.Text())
		var name string
		switch {
		case ipv6 && len(f) == 10 && strings.Trim(f[0], "0") == "" && f[1] == "00" && f[9] != "lo":
			name = f[9]
		case !ipv6 && len(f) >= 8 && f[1] == "00000000" && f[7] == "00000000":
			name = f[0]
		default:
			continue
		}
		if !slices.Contains(found, name) {
			found = append(found, name)
		}
	}
	return found
}
