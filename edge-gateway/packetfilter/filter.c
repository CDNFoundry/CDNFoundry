// SPDX-License-Identifier: GPL-2.0 OR Apache-2.0
//go:build ignore

// The line above keeps this BPF source out of the Go build, which refuses C files next to Go files; the image compiles it with clang.
// Early packet filter for edge and DNS hosts. It drops packets that no correct stack sends and limits new TCP
// connections and UDP packets per source (IPv4 address, IPv6 /64). Everything else reaches the kernel unchanged.
// It cannot absorb a flood larger than the uplink, and sources spread over many addresses are not held back.
#include <linux/bpf.h>
#include <linux/if_ether.h>
#include <linux/in.h>
#include <linux/ip.h>
#include <linux/ipv6.h>
#include <linux/tcp.h>
#include <linux/udp.h>
#include <bpf/bpf_endian.h>
#include <bpf/bpf_helpers.h>

#define SOURCES 65536 // entries of each rate table; the least recently used source is forgotten first
#define ALLOWED 1024
#define EXTENSION_HEADERS 6

// One counter per (verdict, family); the order is shared with the loader.
enum { PASSED, ALLOWLISTED, MALFORMED, SYN_RATE, UDP_RATE, VERDICTS };

struct vlan { __be16 tci; __be16 proto; };
struct key4 { __u32 prefixlen; __u8 addr[4]; };
struct key6 { __u32 prefixlen; __u8 addr[16]; };

// Set by the loader before the program is loaded. A rate is one packet per interval; burst is in time.
volatile const __u64 syn_interval = 1000000, syn_burst = 2000000000;
volatile const __u64 udp_interval = 100000, udp_burst = 2000000000;

struct { __uint(type, BPF_MAP_TYPE_LPM_TRIE); __uint(max_entries, ALLOWED); __uint(map_flags, BPF_F_NO_PREALLOC); __type(key, struct key4); __type(value, __u8); } allow4 SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_LPM_TRIE); __uint(max_entries, ALLOWED); __uint(map_flags, BPF_F_NO_PREALLOC); __type(key, struct key6); __type(value, __u8); } allow6 SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_LRU_HASH); __uint(max_entries, SOURCES); __type(key, __u32); __type(value, __u64); } syn4 SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_LRU_HASH); __uint(max_entries, SOURCES); __type(key, __u64); __type(value, __u64); } syn6 SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_LRU_HASH); __uint(max_entries, SOURCES); __type(key, __u32); __type(value, __u64); } udp4 SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_LRU_HASH); __uint(max_entries, SOURCES); __type(key, __u64); __type(value, __u64); } udp6 SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY); __uint(max_entries, VERDICTS * 2); __type(key, __u32); __type(value, __u64); } counters SEC(".maps");

static __always_inline int verdict(__u32 kind, __u32 v6)
{
	__u32 index = kind * 2 + v6;
	__u64 *value = bpf_map_lookup_elem(&counters, &index);

	if (value)
		(*value)++;
	return kind == PASSED || kind == ALLOWLISTED ? XDP_PASS : XDP_DROP;
}

// Generic cell rate algorithm: the value is the time at which the source's allowance is used up. Concurrent CPUs may
// let a few more packets through, never fewer.
static __always_inline int over_limit(void *map, const void *key, __u64 interval, __u64 burst)
{
	__u64 now = bpf_ktime_get_ns(), next;
	__u64 *used = bpf_map_lookup_elem(map, key);

	if (!used) {
		next = now + interval;
		bpf_map_update_elem(map, key, &next, BPF_ANY);
		return 0;
	}
	next = *used > now ? *used : now;
	if (next - now > burst)
		return 1;
	*used = next + interval;
	return 0;
}

// Checks the transport header and applies the source's limit. `length` is what the IP header says follows it.
static __always_inline int transport(void *l4, void *data_end, __u8 protocol, __u32 length, int first, int whole, __u32 v6, const void *source)
{
	if (protocol == IPPROTO_TCP) {
		struct tcphdr *tcp = l4;
		__u8 flags;

		if (!first) // later fragments carry no TCP header
			return verdict(PASSED, v6);
		if ((void *)(tcp + 1) > data_end || length < sizeof(*tcp) || tcp->doff < 5 || (whole && (__u32)tcp->doff * 4 > length) || tcp->dest == 0)
			return verdict(MALFORMED, v6);
		flags = ((__u8 *)tcp)[13] & 0x3f; // FIN SYN RST PSH ACK URG
		if (flags == 0 || ((flags & 0x02) && (flags & 0x05))) // no flag, or SYN with FIN or RST
			return verdict(MALFORMED, v6);
		if ((flags & 0x12) == 0x02 && over_limit(v6 ? (void *)&syn6 : (void *)&syn4, source, syn_interval, syn_burst))
			return verdict(SYN_RATE, v6);
	} else if (protocol == IPPROTO_UDP) {
		struct udphdr *udp = l4;

		if (first) {
			if ((void *)(udp + 1) > data_end || length < sizeof(*udp) || udp->dest == 0 ||
			    bpf_ntohs(udp->len) < sizeof(*udp) || (whole && bpf_ntohs(udp->len) > length))
				return verdict(MALFORMED, v6);
		}
		if (over_limit(v6 ? (void *)&udp6 : (void *)&udp4, source, udp_interval, udp_burst))
			return verdict(UDP_RATE, v6);
	}
	return verdict(PASSED, v6);
}

static __always_inline int ipv4(void *l3, void *data_end)
{
	struct iphdr *ip = l3;
	struct key4 key = { .prefixlen = 32 };
	__u32 header, total, source;
	__u16 fragment;

	if ((void *)(ip + 1) > data_end)
		return verdict(MALFORMED, 0);
	__builtin_memcpy(key.addr, &ip->saddr, 4);
	if (bpf_map_lookup_elem(&allow4, &key))
		return verdict(ALLOWLISTED, 0);
	header = ip->ihl * 4;
	total = bpf_ntohs(ip->tot_len);
	source = ip->saddr;
	// Multicast, reserved and broadcast addresses are never a source.
	if (ip->version != 4 || header < sizeof(*ip) || total < header || (__u64)total > (__u64)(data_end - l3) || key.addr[0] >= 224)
		return verdict(MALFORMED, 0);
	if (header > 60 || l3 + header > data_end)
		return verdict(MALFORMED, 0);
	fragment = bpf_ntohs(ip->frag_off);
	return transport(l3 + header, data_end, ip->protocol, total - header, !(fragment & 0x1fff), !(fragment & 0x3fff), 0, &source);
}

static __always_inline int ipv6(void *l3, void *data_end)
{
	struct ipv6hdr *ip = l3;
	struct key6 key = { .prefixlen = 128 };
	void *next = l3 + sizeof(*ip);
	__u32 length, i;
	__u64 source;
	__u8 protocol;
	int first = 1, whole = 1;

	if ((void *)(ip + 1) > data_end)
		return verdict(MALFORMED, 1);
	__builtin_memcpy(key.addr, &ip->saddr, 16);
	if (bpf_map_lookup_elem(&allow6, &key))
		return verdict(ALLOWLISTED, 1);
	length = bpf_ntohs(ip->payload_len);
	if (ip->version != 6 || (__u64)length > (__u64)(data_end - next) || key.addr[0] == 0xff)
		return verdict(MALFORMED, 1);
	__builtin_memcpy(&source, &ip->saddr, 8);
	protocol = ip->nexthdr;
	for (i = 0; i < EXTENSION_HEADERS; i++) {
		__u8 *extension = next;
		__u32 size;

		if (protocol != IPPROTO_HOPOPTS && protocol != IPPROTO_ROUTING && protocol != IPPROTO_DSTOPTS && protocol != IPPROTO_FRAGMENT && protocol != IPPROTO_AH)
			return transport(next, data_end, protocol, length, first, whole, 1, &source);
		if ((void *)(extension + 8) > data_end)
			return verdict(MALFORMED, 1);
		if (protocol == IPPROTO_FRAGMENT) {
			__u16 offset = ((__u16)extension[2] << 8) | extension[3];

			first = first && !(offset & 0xfff8);
			whole = whole && !(offset & 0xfff9);
			size = 8;
		} else if (protocol == IPPROTO_AH) {
			size = ((__u32)extension[1] + 2) * 4;
		} else {
			size = ((__u32)extension[1] + 1) * 8;
		}
		if (length && size > length)
			return verdict(MALFORMED, 1);
		length = length ? length - size : 0;
		protocol = extension[0];
		next += size;
	}
	return verdict(MALFORMED, 1); // a chain longer than any real packet would hide the transport header
}

SEC("xdp")
int cdnf_filter(struct xdp_md *ctx)
{
	void *data = (void *)(long)ctx->data, *data_end = (void *)(long)ctx->data_end;
	struct ethhdr *ethernet = data;
	void *l3 = data + sizeof(*ethernet);
	__be16 protocol;
	int i;

	if (l3 > data_end)
		return XDP_PASS;
	protocol = ethernet->h_proto;
	for (i = 0; i < 2 && (protocol == bpf_htons(ETH_P_8021Q) || protocol == bpf_htons(ETH_P_8021AD)); i++) {
		struct vlan *tag = l3;

		if ((void *)(tag + 1) > data_end)
			return XDP_PASS;
		protocol = tag->proto;
		l3 += sizeof(*tag);
	}
	if (protocol == bpf_htons(ETH_P_IP))
		return ipv4(l3, data_end);
	if (protocol == bpf_htons(ETH_P_IPV6))
		return ipv6(l3, data_end);
	return XDP_PASS; // ARP and everything that is not IP
}

char _license[] SEC("license") = "Dual BSD/GPL";
