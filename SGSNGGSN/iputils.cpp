/*
* Copyright 2011, 2014 Range Networks, Inc.
*
* This software is distributed under multiple licenses;
* see the COPYING file in the main directory for licensing
* information for this specific distribution.
*
* This use of this software may be subject to additional restrictions.
* See the LEGAL file in the main directory for details.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
*/

#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <getopt.h>
#include <errno.h>
#include <signal.h>
#include <sys/fcntl.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <netinet/in.h>
#include <arpa/inet.h>

#include <netdb.h>			// pat added for gethostbyname

#include "ipcompat.h"

#include <net/if.h>
#include <sys/sockio.h>
#include <sys/ioctl.h>			// pat added.	This defines NCC, which is bad, because used in GSMConfig.h
#include <sys/uio.h>
#include <sys/sysctl.h>
#include <sys/kern_control.h>
#include <sys/sys_domain.h>
#include <net/if_utun.h>
#include <ifaddrs.h>
#undef NCC	// Just in case you want to include GSM files later.
#include <assert.h>				// pat added
#include <stdarg.h>				// pat added
#include <sys/time.h>				// pat added.
#include <time.h>				// pat added.
#include <sys/types.h>
#include <sys/wait.h>
#include <ctype.h>
#include "miniggsn.h"
#include <Globals.h>		// for gConfig
#include <Utils.h>

namespace SGSN {
#define EXPORT
// Returns fractional seconds.
double pat_timef()
{   
    struct timeval tv;
	gettimeofday(&tv,NULL);
	return tv.tv_usec / 1000000.0 + tv.tv_sec;
}

double pat_elapsedf()
{
	static double start = 0;
	double now = pat_timef();
	if (start == 0) start = now;
	return now - start;
}


// ip address is in network order;  return as dotted string.
EXPORT char *ip_ntoa(int32_t ip, char *buf)
{
	static char sbuf[30];
	if (buf == NULL) { buf = sbuf;}
	ip = ntohl(ip);
	sprintf(buf,"%d.%d.%d.%d",(ip>>24)&0xff,(ip>>16)&0xff,(ip>>8)&0xff,ip&0xff);
	return buf;
}

// Given an address like "192.168.1.0/24" return the base ip and the mask.
EXPORT bool ip_addr_crack(const char *input,uint32_t *paddr, uint32_t *pmask)
{
	char ip_buf[42];
	if (strlen(input) > 40) return false;
	strcpy(ip_buf,input);
	// Look for the '/';
	char *sl = strchr(ip_buf,'/');
	if (sl) *sl = 0;
	*paddr = inet_addr(ip_buf);
	if (sl == 0) {
		// Indicates no mask specified:
		*pmask = 0;
	} else {
		int maskbits = atoi(sl+1);
		if (maskbits < 0 || maskbits >32) {
			*pmask = 0;		// be safe.
			return false;	// but return invalid.
		}
		*pmask = htonl(~ ( (1u<<(32-maskbits)) - 1 ));
	}
	return true;
}

EXPORT char *ip_sockaddr2a(void * /*struct sockaddr * */ sap,char *buf)
{
	static char sbuf[100];
	if (buf == NULL) { buf = sbuf;}
	struct sockaddr_in *to = (struct sockaddr_in*)sap;
	sprintf(buf,"proto=%d%s port=%d ip=%s",
		ntohs(to->sin_family),
		to->sin_family == AF_INET ? "(AF_INET)" : "",
		ntohs(to->sin_port),
		ip_ntoa(to->sin_addr.s_addr,NULL));
	return buf;
}

// Add an address to the interface.  ifname is like "eth0" or "tun1"
// You have to be root to do this.
// Note that if you want to bind to a non-local address must set the ip_nonlocal_bind
// kernel option set in /proc.  Update: that did not work, so use ip_addr_add()
// on the ethernet card if you want to send directly to the machine.
EXPORT const char *ip_proto_name(int ipproto)
{
	static char buf[10];
    switch(ipproto) {
		case IPPROTO_TCP: return "tcp";
		case IPPROTO_UDP: return "udp";
		case IPPROTO_ICMP: return "icmp";
		default: sprintf(buf,"%d",ipproto); return buf;
	}
}

// IP standard checksum, see wikipedia "IPv4 Header"
// len is in bytes, will normally be 20 == sizeof(struct iphdr).
EXPORT unsigned int ip_checksum(void *ptr, unsigned len, void *dummyhdr)
{
	//if (len != 20) printf("WARNING: unexpected header length in ip_checksum\n");
    uint32_t i, sum = 0;
    uint16_t *pp = (uint16_t*)ptr;
	while (len > 1) { sum += *pp++; len -= 2; }
	if (len == 1) {
		uint16_t foo = 0;
		unsigned char *cp = (unsigned char*)&foo;
		*cp = *(unsigned char *)pp;
		sum += foo;
	}
	if (dummyhdr) {	// For TCP and UDP the dummy header is 3 words = 6 shorts.
		pp = (uint16_t*)dummyhdr;
		for (i = 0; i < 6; i++) { sum += pp[i]; }
	}
	//printf("intermediate sum=0x%x\n",sum);
    // Convert from 2s complement to 1s complement:
	//sum = ((sum >> 16)&0xffff) + (sum & 0xffff); /* add hi 16 to low 16 */
	sum = ((sum >> 16)) + (sum & 0xffff); /* add hi 16 to low 16 */
	sum += (sum >> 16);         /* add carry */
	//printf("intermediate sum16=0x%x result=0x%x\n",sum,~sum);
    return 0xffff & ~sum;
}

#if 0
// from ifconfig.c - skfd is undefined
static int set_ip_using(const char *name, int c, unsigned long ip)
{
    struct ifreq ifr;
    struct sockaddr_in sin;

    /*safe_*/strncpy(ifr.ifr_name, name, IFNAMSIZ);
    memset(&sin, 0, sizeof(struct sockaddr));
    sin.sin_family = AF_INET;
    sin.sin_addr.s_addr = ip;
    memcpy(&ifr.ifr_addr, &sin, sizeof(struct sockaddr));
    if (ioctl(skfd, c, &ifr) < 0)
    return -1;
    return 0;
}
#endif

EXPORT void ip_hdr_dump(unsigned char *packet, const char *msg)
{
	struct iptcp {	// This is only accurate if no ip options specified.
		struct iphdr ip;
		struct tcphdr tcp;
	};
	struct iptcp *pp = (struct iptcp*)packet;
	char nbuf[100];
	printf("%s: ",msg);
	printf("%d bytes protocol=%d saddr=%s daddr=%s version=%d ihl=%d tos=%d id=%d\n",
		ntohs(pp->ip.tot_len),pp->ip.protocol,ip_ntoa(pp->ip.saddr,nbuf),ip_ntoa(pp->ip.daddr,NULL),
		pp->ip.version,pp->ip.ihl,pp->ip.tos, ntohs(pp->ip.id));
	printf("\tcheck=%d computed=%d frag=%d ttl=%d\n",
		pp->ip.check,ip_checksum(packet,sizeof(struct iphdr),NULL),
		ntohs(pp->ip.frag_off),pp->ip.ttl);
	printf("\ttcp SYN=%d ACK=%d FIN=%d RES=%d sport=%u dport=%u\n",
		pp->tcp.syn,pp->tcp.ack,pp->tcp.fin,pp->tcp.rst,
		ntohs(pp->tcp.source),ntohs(pp->tcp.dest));
	printf("\t\tseq=%u ackseq=%u window=%u check=%u\n",
		ntohl(pp->tcp.seq),ntohl(pp->tcp.ack_seq),htons(pp->tcp.window),htons(pp->tcp.check));
}

// Run the command.
// This is not ip specific, but used to call linux "ip" and "route" commands.
// If commands starts with '|', capture stdout and return the file descriptor to read it.
EXPORT int runcmd(const char *path, ...)
{
	int pipefd[2];
	int dopipe = 0;
	if (*path == '|') {
		path++;
		dopipe = 1;
		if (pipe(pipefd) == -1) {
			MGERROR("could not create pipe: %s",strerror(errno));
			return -1;
		}
	}
	int pid = fork();
	if (pid == -1) {
		MGERROR("could not fork: %s",strerror(errno));
		return -1;
	}
	if (pid) {	// This is the parent; wait for child to exit, then return childs status.
		int status;
		if (dopipe) {
			close(pipefd[1]); // Close unused write end of pipe.
		}
		for (int quartersecs = 0; quartersecs < 5*4; quartersecs++) {
			if (waitpid(pid,&status,WNOHANG) == pid) {
				// WARNING: This assumes the amount of info returned by the command
				// is small enough to fit in the pipe.
				return dopipe ? pipefd[0] : status;	// Return read end of pipe, if piped.
			}
			usleep(250*1000);
		}
		MGERROR("sub-process did not complete in 5 seconds: %s",path);
		return -1;
	}
	// This is the child process.
	if (dopipe) {
		close(pipefd[0]); // Close unused read end of pipe.
		dup2(pipefd[1],1);	// Capture stdout to pipe.
		close(pipefd[1]);	// Close now redundant fd.
	}

	// Gather args into argc,argv;
	int argc = 0; char *argv[100];
	va_list ap;
	va_start(ap, path);
	do {
		argv[argc] = va_arg(ap,char*);
	} while (argv[argc++]);
	argv[argc] = NULL;
	va_end(ap);

	// Print them out.
	// But dont print if piped, because it goes into the pipe!
	if (! dopipe) {
		char buf[208], *bp = buf, *ep = &buf[200];
		int i;
		for (i = 0; argv[i]; i++) {
			int len = strlen(argv[i]);
			if (bp + len > ep) { strcpy(bp,"..."); break; }
			strcpy(bp,argv[i]);
			bp += len;
			*bp++ = ' ';
			*bp = 0;
		}
		buf[200] = 0;
		MGINFO("%s",buf);
	}

	// exec them.
	execv(path,argv);
	_exit(2);	// Just in case.
	return 0;	// This is never used.
}


// Mobile data without running the cell as root: the openbts-net helper (package/macos/net) runs as
// root only while this connection is open. It makes the utun, the route, forwarding and NAT, and
// hands the open utun back over this socket. Closing the socket (or dying) makes it undo all of that,
// so the socket is kept open for as long as the process lives.
static int helper_socket = -1;

static int helper_tun_open(const char *addrstr)
{
	const char *path = getenv("OPENBTS_NET_SOCKET");
	if (path == NULL || *path == 0) { path = "/var/run/org.openbts.net.sock"; }
	if (strcmp(addrstr,"192.168.99.0/24") != 0) {
		MGINFO("GGSN: openbts-net only serves 192.168.99.0/24, not %s; trying without it",addrstr);
		return -1;
	}
	struct sockaddr_un sa;
	memset(&sa,0,sizeof(sa));
	sa.sun_family = AF_UNIX;
	if (strlen(path) >= sizeof(sa.sun_path)) { return -1; }
	strcpy(sa.sun_path,path);
	int sock = socket(AF_UNIX,SOCK_STREAM,0);
	if (sock < 0) { return -1; }
	if (connect(sock,(struct sockaddr*)&sa,sizeof(sa)) < 0) {
		MGINFO("GGSN: no openbts-net helper at %s (%s); trying to do it here",path,strerror(errno));
		close(sock);
		return -1;
	}
	struct timeval tv;
	tv.tv_sec = 20; tv.tv_usec = 0;	// the helper runs pfctl and ifconfig before it answers
	setsockopt(sock,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof(tv));
	const char request[] = "OPEN 192.168.99.0/24\n";
	if (write(sock,request,sizeof(request) - 1) != (ssize_t) (sizeof(request) - 1)) {
		close(sock);
		return -1;
	}
	char text[200];
	char control[CMSG_SPACE(sizeof(int))];
	struct iovec iov;
	iov.iov_base = text;
	iov.iov_len = sizeof(text) - 1;
	struct msghdr msg;
	memset(&msg,0,sizeof(msg));
	msg.msg_iov = &iov;
	msg.msg_iovlen = 1;
	msg.msg_control = control;
	msg.msg_controllen = sizeof(control);
	ssize_t n = recvmsg(sock,&msg,0);
	if (n <= 0) {
		MGERROR("GGSN: openbts-net did not answer: %s\n",strerror(errno));
		close(sock);
		return -1;
	}
	text[n] = 0;
	while (n > 0 && (text[n-1] == '\n' || text[n-1] == '\r')) { text[--n] = 0; }
	struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
	int fd = -1;
	if (c && c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS && c->cmsg_len == CMSG_LEN(sizeof(int))) {
		memcpy(&fd,CMSG_DATA(c),sizeof(int));
	}
	if (strncmp(text,"OK ",3) != 0 || fd < 0) {
		MGERROR("GGSN: openbts-net refused: %s\n",text);
		if (fd >= 0) { close(fd); }
		close(sock);
		return -1;
	}
	fcntl(fd,F_SETFD,FD_CLOEXEC);
	fcntl(sock,F_SETFD,FD_CLOEXEC);
	helper_socket = sock;
	MGINFO("GGSN tunnel from openbts-net: %s",text + 3);
	return fd;
}

// The addrstr is the tunnel address and must include the mask, eg: "192.168.2.0/24"
EXPORT int ip_tun_open(const char *tname, const char *addrstr) // int32_t ipaddr, int maskbits)
{
	// macOS has no /dev/net/tun. A utun interface is made by connecting a control
	// socket to the kernel's utun control; the kernel picks the unit number, so
	// the configured tunnel name (tname) cannot be honoured. Needs root.
	// The interface lives as long as this fd does, so unlike Linux there is no
	// persistent device to attach to or clean up.
	if (geteuid() != 0 || getenv("OPENBTS_NET_SOCKET") != NULL) {
		int helped = helper_tun_open(addrstr);
		if (helped >= 0) { return helped; }
	}
	int fd = socket(PF_SYSTEM,SOCK_DGRAM,SYSPROTO_CONTROL);
	if (fd < 0) {
		MGERROR("could not create utun control socket: %s\n",strerror(errno));
		return -1;
	}
	struct ctl_info info;
	memset(&info,0,sizeof(info));
	strlcpy(info.ctl_name,UTUN_CONTROL_NAME,sizeof(info.ctl_name));
	if (ioctl(fd,CTLIOCGINFO,&info) < 0) {
		MGERROR("could not look up %s: %s\n",UTUN_CONTROL_NAME,strerror(errno));
		close(fd);
		return -1;
	}
	struct sockaddr_ctl sc;
	memset(&sc,0,sizeof(sc));
	sc.sc_len = sizeof(sc);
	sc.sc_family = AF_SYSTEM;
	sc.ss_sysaddr = AF_SYS_CONTROL;
	sc.sc_id = info.ctl_id;
	sc.sc_unit = 0;		// 0 = let the kernel choose utunN
	if (connect(fd,(struct sockaddr*)&sc,sizeof(sc)) < 0) {
		MGERROR("could not create a utun interface (OpenBTS needs to run as root for GPRS): %s\n",strerror(errno));
		close(fd);
		return -1;
	}
	char ifname[IFNAMSIZ];
	socklen_t ifnamelen = sizeof(ifname);
	if (getsockopt(fd,SYSPROTO_CONTROL,UTUN_OPT_IFNAME,ifname,&ifnamelen) < 0) {
		MGERROR("could not get the utun interface name: %s\n",strerror(errno));
		close(fd);
		return -1;
	}
	fcntl(fd,F_SETFD,FD_CLOEXEC);	// the ifconfig/route children must not inherit it.
	MGINFO("GGSN tunnel is %s (configured name %s is not used on this platform)",ifname,tname);

	// A point-to-point utun needs a local and a peer address to come up. The MS
	// addresses are routed to it below, so these only have to be unused: TEST-NET-1
	// (RFC 5737), which is never routed (link-local would overlap other interfaces).
	// (On Linux this is the "proxy arp" magic described below; here there is no ARP.)
	int status = runcmd("/sbin/ifconfig","ifconfig",ifname,"inet","192.0.2.1","192.0.2.2","up",NULL);
	if (status != 0) {
		MGERROR("ifconfig %s failed, status=%d\n",ifname,status);
		close(fd);
		return -1;
	}
	status = runcmd("/sbin/route","route","-n","add","-net",addrstr,"-interface",ifname,NULL);
	if (status != 0) {
		MGERROR("route add %s to %s failed, status=%d\n",addrstr,ifname,status);
		close(fd);
		return -1;
	}
	return fd;
}

// Read one IPv4 packet from the tunnel into buf, returning its length (negative on error).
// utun, unlike Linux IFF_TUN|IFF_NO_PI, puts a 4 byte address family in front of every
// packet, so that is stripped here. The kernel also sends IPv6 (neighbor discovery, ...)
// to any new interface; the GGSN is IPv4 only, so that is dropped.
EXPORT int ip_tun_read(int fd, void *buf, size_t maxlen)
{
	for (;;) {
		uint32_t af;
		struct iovec iov[2];
		iov[0].iov_base = &af;	iov[0].iov_len = sizeof(af);
		iov[1].iov_base = buf;	iov[1].iov_len = maxlen;
		ssize_t n = readv(fd,iov,2);
		if (n < 0) { return -1; }
		if (n < (ssize_t) sizeof(af)) { return 0; }
		if (af != htonl(AF_INET)) { continue; }
		return (int) (n - sizeof(af));
	}
}

// Write one IP packet to the tunnel, returning its length (negative on error).
EXPORT int ip_tun_write(int fd, const void *buf, size_t len)
{
	uint32_t af = htonl((len > 0 && (((const unsigned char*)buf)[0] >> 4) == 6) ? AF_INET6 : AF_INET);
	struct iovec iov[2];
	iov[0].iov_base = &af;				iov[0].iov_len = sizeof(af);
	iov[1].iov_base = const_cast<void*>(buf);	iov[1].iov_len = len;
	ssize_t n = writev(fd,iov,2);
	if (n < 0) { return -1; }
	return n >= (ssize_t) sizeof(af) ? (int) (n - sizeof(af)) : 0;
}

void ip_init()
{
	// Forward packets between the tunnel and the uplink. Needs root; without root the
	// openbts-net helper does this when the tunnel is opened.
	if (geteuid() != 0) { return; }	// not root: openbts-net turns forwarding on, if it is used
	int one = 1;
	if (sysctlbyname("net.inet.ip.forwarding",NULL,NULL,&one,sizeof(one)) < 0) {
		MGERROR("could not enable net.inet.ip.forwarding: %s\n",strerror(errno));
	}
}

static int ip_getDnsDefault(uint32_t *dns)
{
	int nfnd = 0;
	FILE *pf = fopen("/etc/resolv.conf","r");
	if (pf == NULL) {
		MGERROR("GGSN: DNS servers: error: could not open /etc/resolv.conf\n");
		return 0;
	}
	char buf[300];
	while (fgets(buf,299,pf)) {
		buf[299] = 0;
		char *cp = buf;
		while (*cp && isspace(*cp)) cp++;
		if (0 == strncasecmp(cp,"nameserver",strlen("nameserver"))) {
			cp += strlen("nameserver");
			while (*cp && isspace(*cp)) cp++;
			uint32_t addr;
			if (0 == inet_aton(cp,(struct in_addr*) &addr)) {
				MGERROR("GGSN: Error: Invalid IP address in /etc/resolv.conf at: %s\n",buf);
				continue;
			}
			dns[nfnd++] = addr;
			if (nfnd == 2) break;
		}
	}
	fclose(pf);
	return nfnd;
}

// If a DNS option was specified, put the addresses in dns[2] and return number found.
// The DNS may be a list of space separated servers.
static int ip_getDnsOption(uint32_t *dns)
{
	std::string sdns = gConfig.getStr("GGSN.DNS");
	int len = sdns.length();
	if (len <= 0) {return 0;}

	char *copy = strcpy((char*)alloca(len+1),sdns.c_str());	// make a copy of the option string.
	// Insist on dotted notation to catch stupid errors like setting it to '1' by mistake
	if (!strchr(copy,'.')) {
		MGWARN("Invalid GGSN.DNS option ignored: '%s'",copy);
		return 0;
	}
	char *argv[3];
	int argc = cstrSplit(copy,argv,3);						// split into argv
	if (argc > 2) {
		MGWARN("GGSN: invalid GGSN.DNS option, more than 2 servers specified: '%s'\n",sdns.c_str());
		// But go ahead and use the first two.
		argc = 2;
	}

	for (int i = 0; i < argc; i++) {
		if (0 == inet_aton(argv[i],(struct in_addr*) &dns[i])) {	// is it an invalid IP address?
			// failed.
			MGERROR("GGSN: unrecognized GGSN.DNS option: %s\n",sdns.c_str());
			return i;
		}
	}
	return argc;
}

// Find the dns addresses.  Return the number of dns addresses found.
// dns must point to uint32_t dns[2];
EXPORT int ip_finddns(uint32_t *dns)
{
	dns[0] = dns[1] = 0;
	int nfnd = ip_getDnsOption(dns);
	if (!nfnd) {
		nfnd = ip_getDnsDefault(dns);
	}

	// Print out the dns servers whenever they change.
	// If dns were not found, they will print as 0s, which is a good enough message.
	static uint32_t prevdns[2] = {0,0};
	if (dns[0] == 0) {
		// This is a disaster.
		MGWARN("GGSN: No DNS servers found; GPRS service will not work");
	} else if (dns[0] != prevdns[0] || dns[1] != prevdns[1]) {
		char bf[2][30];
		MGINFO("GGSN: DNS servers: %s %s",ip_ntoa(dns[0],bf[0]),ip_ntoa(dns[1],bf[1]));
		prevdns[0] = dns[0];
		prevdns[1] = dns[1];
	}
	return nfnd;
}

// Return an array of ip addresses (network order), terminated by a -1 address:
// the IPv4 addresses of the interfaces that are up, except loopback.
EXPORT uint32_t *ip_findmyaddr()
{
	const int maxaddrs = 5;
	static uint32_t addrs[maxaddrs+1];
	int n = 0;
	struct ifaddrs *ifap = NULL;
	if (getifaddrs(&ifap) == 0) {
		for (struct ifaddrs *ifa = ifap; ifa && n < maxaddrs; ifa = ifa->ifa_next) {
			if (!ifa->ifa_addr || ifa->ifa_addr->sa_family != AF_INET) { continue; }
			if (!(ifa->ifa_flags & IFF_UP) || (ifa->ifa_flags & IFF_LOOPBACK)) { continue; }
			uint32_t addr = ((struct sockaddr_in*)ifa->ifa_addr)->sin_addr.s_addr;
			if (addr != 0 && addr != (unsigned)-1) { addrs[n++] = addr; }
		}
		freeifaddrs(ifap);
	}
	addrs[n] = (unsigned) -1;	// terminate the list; converts to all 1s
	return addrs;
}

}; // namespace
