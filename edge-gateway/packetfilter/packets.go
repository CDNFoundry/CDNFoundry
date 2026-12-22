package main

import (
	"encoding/binary"
	"net/netip"
)

const (
	tcpSYN = 0x02
	tcpACK = 0x10
)

// frame builds an Ethernet frame with a minimal TCP or UDP packet, for the self-test that runs the program in the
// kernel before it is attached. Checksums stay zero: the program does not read them.
func frame(source netip.Addr, protocol byte, port uint16, flags byte) []byte {
	l4 := make([]byte, 8)
	if protocol == 6 {
		l4 = make([]byte, 20)
		l4[12], l4[13] = 5<<4, flags
	}
	binary.BigEndian.PutUint16(l4[0:], 40000)
	binary.BigEndian.PutUint16(l4[2:], port)
	if protocol == 17 {
		binary.BigEndian.PutUint16(l4[4:], 8)
	}
	out := make([]byte, 14)
	if source.Is4() {
		binary.BigEndian.PutUint16(out[12:], 0x0800)
		ip := make([]byte, 20)
		ip[0], ip[8], ip[9] = 0x45, 64, protocol
		binary.BigEndian.PutUint16(ip[2:], uint16(20+len(l4)))
		s := source.As4()
		copy(ip[12:], s[:])
		copy(ip[16:], []byte{192, 0, 2, 1})
		out = append(out, ip...)
	} else {
		binary.BigEndian.PutUint16(out[12:], 0x86dd)
		ip := make([]byte, 40)
		ip[0], ip[6], ip[7] = 0x60, protocol, 64
		binary.BigEndian.PutUint16(ip[4:], uint16(len(l4)))
		s := source.As16()
		copy(ip[8:], s[:])
		d := netip.MustParseAddr("2001:db8::1").As16()
		copy(ip[24:], d[:])
		out = append(out, ip...)
	}
	out = append(out, l4...)
	for len(out) < 60 {
		out = append(out, 0)
	}
	return out
}
