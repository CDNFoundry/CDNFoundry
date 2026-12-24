package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"time"

	"github.com/cilium/ebpf"
	"github.com/cilium/ebpf/link"
	"github.com/cilium/ebpf/rlimit"
)

const (
	xdpDrop = 1
	xdpPass = 2
)

// filter is the loaded program. The attachments live only as long as this process holds them, so a stopped or killed
// loader leaves the host without a filter.
type filter struct {
	collection *ebpf.Collection
	links      []link.Link
}

func interval(rate uint64) (each, burst uint64) {
	each = uint64(time.Second) / rate
	return each, (2*rate - 1) * each // a source may send two seconds of its rate at once
}

func load(cfg config) (*filter, error) {
	_ = rlimit.RemoveMemlock() // kernels before 5.11; later ones do not need it
	spec, err := ebpf.LoadCollectionSpec(cfg.Object)
	if err != nil {
		return nil, fmt.Errorf("read the program: %w", err)
	}
	synEach, synBurst := interval(cfg.SynPerSecond)
	udpEach, udpBurst := interval(cfg.UDPPerSecond)
	for name, value := range map[string]uint64{"syn_interval": synEach, "syn_burst": synBurst, "udp_interval": udpEach, "udp_burst": udpBurst} {
		variable := spec.Variables[name]
		if variable == nil {
			return nil, fmt.Errorf("the program has no setting %s", name)
		}
		if err := variable.Set(value); err != nil {
			return nil, err
		}
	}
	collection, err := ebpf.NewCollection(spec)
	if err != nil {
		return nil, fmt.Errorf("the kernel refused the program: %w", err)
	}
	f := &filter{collection: collection}
	if err := f.selfTest(); err != nil {
		f.close()
		return nil, fmt.Errorf("self-test failed: %w", err)
	}
	if err := f.allow(cfg.Allow); err != nil {
		f.close()
		return nil, err
	}
	return f, nil
}

// selfTest runs the loaded program on sample packets before it may touch traffic: ordinary requests must pass and a
// packet no stack sends must not. The samples use documentation addresses, and their trace in the tables is cleared.
func (f *filter) selfTest() error {
	program := f.collection.Programs["cdnf_filter"]
	v4, v6 := netip.MustParseAddr("198.51.100.7"), netip.MustParseAddr("2001:db8:ffff::7")
	for _, sample := range []struct {
		name string
		data []byte
		want uint32
	}{
		{"DNS query over IPv4", frame(v4, 17, 53, 0), xdpPass},
		{"DNS query over IPv6", frame(v6, 17, 53, 0), xdpPass},
		{"new connection over IPv4", frame(v4, 6, 443, tcpSYN), xdpPass},
		{"new connection over IPv6", frame(v6, 6, 443, tcpSYN), xdpPass},
		{"established connection", frame(v4, 6, 443, tcpACK), xdpPass},
		{"packet with no TCP flag", frame(v4, 6, 443, 0), xdpDrop},
	} {
		got, err := program.Run(&ebpf.RunOptions{Data: sample.data})
		if err != nil {
			return fmt.Errorf("%s: %w", sample.name, err)
		}
		if got != sample.want {
			return fmt.Errorf("%s: the program answered %d, not %d", sample.name, got, sample.want)
		}
	}
	for _, name := range []string{"syn4", "udp4"} {
		a := v4.As4()
		if err := f.collection.Maps[name].Delete(a[:]); err != nil && !errors.Is(err, ebpf.ErrKeyNotExist) {
			return err
		}
	}
	for _, name := range []string{"syn6", "udp6"} {
		a := v6.As16()
		if err := f.collection.Maps[name].Delete(a[:8]); err != nil && !errors.Is(err, ebpf.ErrKeyNotExist) {
			return err
		}
	}
	counters := f.collection.Maps["counters"]
	processors, err := ebpf.PossibleCPU()
	if err != nil {
		return err
	}
	for i := uint32(0); i < counters.MaxEntries(); i++ {
		if err := counters.Put(i, make([]uint64, processors)); err != nil {
			return err
		}
	}
	return nil
}

func (f *filter) allow(prefixes []netip.Prefix) error {
	for _, prefix := range prefixes {
		name, address := "allow4", prefix.Addr().AsSlice()
		if prefix.Addr().Is6() {
			name = "allow6"
		}
		key := binary.NativeEndian.AppendUint32(nil, uint32(prefix.Bits()))
		if err := f.collection.Maps[name].Put(append(key, address...), uint8(1)); err != nil {
			return fmt.Errorf("allow %s: %w", prefix, err)
		}
	}
	return nil
}

// attach puts the program on every interface, in the driver where the driver supports it and in generic mode where it
// does not. It is all or nothing.
func (f *filter) attach(names []string) ([]attachment, error) {
	var done []attachment
	for _, name := range names {
		device, err := net.InterfaceByName(name)
		if err != nil {
			f.detach()
			return nil, fmt.Errorf("interface %s: %w", name, err)
		}
		options := link.XDPOptions{Program: f.collection.Programs["cdnf_filter"], Interface: device.Index, Flags: link.XDPDriverMode}
		mode := "driver"
		attached, err := link.AttachXDP(options)
		if err != nil {
			driverErr := err
			options.Flags, mode = link.XDPGenericMode, "generic"
			if attached, err = link.AttachXDP(options); err != nil {
				f.detach()
				return nil, fmt.Errorf("interface %s refused the program (driver mode: %v; generic mode: %w)", name, driverErr, err)
			}
			fmt.Fprintf(os.Stderr, "packet-filter: %s has no driver mode (%v); using the slower generic mode\n", name, driverErr)
		}
		f.links = append(f.links, attached)
		done = append(done, attachment{Name: name, Mode: mode})
	}
	return done, nil
}

func (f *filter) detach() {
	for _, l := range f.links {
		_ = l.Close()
	}
	f.links = nil
}

func (f *filter) close() {
	f.detach()
	f.collection.Close()
}

func (f *filter) packets() (map[string]uint64, error) {
	out := map[string]uint64{}
	for i, v := range verdicts {
		for j, family := range families {
			var each []uint64
			if err := f.collection.Maps["counters"].Lookup(uint32(i*2+j), &each); err != nil {
				return nil, err
			}
			for _, n := range each {
				out[family+"/"+v.result+"/"+v.reason] += n
			}
		}
	}
	return out, nil
}
