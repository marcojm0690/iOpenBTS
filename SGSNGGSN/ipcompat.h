/*
* Linux-style IP/TCP/UDP header structs for platforms whose libc names them differently.
*
* The GGSN packet code was written against glibc's <netinet/ip.h>, <netinet/tcp.h>
* and <netinet/udp.h>: struct iphdr {ihl, tot_len, saddr, daddr...}, struct tcphdr
* {source, dest, seq, ack_seq, syn...} and struct udphdr {source, dest, len}. BSD and
* macOS spell all of these differently (struct ip {ip_hl, ip_len, ip_src...},
* th_sport, uh_sport...), so on those systems the Linux layouts are declared here.
*
* Include this instead of the three system headers. It must come after any other
* include that needs the system tcphdr/udphdr, because on macOS the names tcphdr
* and udphdr are redirected to the Linux-layout structs below.
*/

#ifndef SGSN_IPCOMPAT_H
#define SGSN_IPCOMPAT_H

#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>
#include <sys/socket.h>
#include <netinet/in.h>
#if defined(__APPLE__)
#include <netinet/in_systm.h>
#endif
#include <netinet/ip.h>
#include <netinet/tcp.h>
#include <netinet/udp.h>

#if defined(__APPLE__)

struct iphdr {
#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
	unsigned int ihl:4;
	unsigned int version:4;
#else
	unsigned int version:4;
	unsigned int ihl:4;
#endif
	uint8_t  tos;
	uint16_t tot_len;
	uint16_t id;
	uint16_t frag_off;
	uint8_t  ttl;
	uint8_t  protocol;
	uint16_t check;
	uint32_t saddr;
	uint32_t daddr;
};

struct linux_tcphdr {
	uint16_t source;
	uint16_t dest;
	uint32_t seq;
	uint32_t ack_seq;
#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
	uint16_t res1:4, doff:4, fin:1, syn:1, rst:1, psh:1, ack:1, urg:1, ece:1, cwr:1;
#else
	uint16_t doff:4, res1:4, cwr:1, ece:1, urg:1, ack:1, psh:1, rst:1, syn:1, fin:1;
#endif
	uint16_t window;
	uint16_t check;
	uint16_t urg_ptr;
};

struct linux_udphdr {
	uint16_t source;
	uint16_t dest;
	uint16_t len;
	uint16_t check;
};

// The system's own struct tcphdr/udphdr (th_sport, uh_sport...) stay reachable through
// <netinet/tcp.h>/<netinet/udp.h>, but every use of these names after this point means
// the Linux layout.
#define tcphdr linux_tcphdr
#define udphdr linux_udphdr

// These are wire formats: fail the build rather than corrupt packets if a compiler lays them out differently.
static_assert(sizeof(struct iphdr) == 20, "iphdr must be 20 bytes");
static_assert(offsetof(struct iphdr, tot_len) == 2, "iphdr.tot_len");
static_assert(offsetof(struct iphdr, frag_off) == 6, "iphdr.frag_off");
static_assert(offsetof(struct iphdr, protocol) == 9, "iphdr.protocol");
static_assert(offsetof(struct iphdr, check) == 10, "iphdr.check");
static_assert(offsetof(struct iphdr, saddr) == 12, "iphdr.saddr");
static_assert(offsetof(struct iphdr, daddr) == 16, "iphdr.daddr");
static_assert(sizeof(struct linux_tcphdr) == 20, "tcphdr must be 20 bytes");
static_assert(offsetof(struct linux_tcphdr, seq) == 4, "tcphdr.seq");
static_assert(offsetof(struct linux_tcphdr, ack_seq) == 8, "tcphdr.ack_seq");
static_assert(offsetof(struct linux_tcphdr, window) == 14, "tcphdr.window");
static_assert(sizeof(struct linux_udphdr) == 8, "udphdr must be 8 bytes");
static_assert(offsetof(struct linux_udphdr, len) == 4, "udphdr.len");

#endif // __APPLE__

#endif
