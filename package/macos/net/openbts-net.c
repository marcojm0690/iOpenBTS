/*
 * openbts-net: the only part of the cell that runs as root, and only while mobile data is in use.
 *
 * launchd owns a unix socket (/var/run/org.openbts.net.sock, mode 0600, owned by the person who
 * installed this) and starts this program when the cell connects to it. For one connection it
 *
 *   1. checks the request is exactly "OPEN 192.168.99.0/24" and that the caller is the socket's owner,
 *   2. creates a utun interface, gives it a placeholder address and routes 192.168.99.0/24 to it,
 *   3. turns on IPv4 forwarding and loads NAT plus blocking rules into the pf anchor "com.apple/openbts",
 *   4. sends the open utun file descriptor to the cell,
 *   5. waits until the cell closes the connection (or dies), then undoes all of it.
 *
 * It takes no settings from the cell: the subnet, the commands and the rules are fixed here, so the
 * cell (or anything running as that user) cannot use it to change anything else on the Mac.
 *
 *   openbts-net                         started by launchd
 *   openbts-net --plan EGRESS UTUN      print the rules and commands for those interface names (no root)
 *   openbts-net --listen PATH           bind PATH itself instead of launchd's socket (testing)
 */

#include <errno.h>
#include <fcntl.h>
#include <ifaddrs.h>
#include <launch.h>
#include <net/if.h>
#include <net/if_utun.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/kern_control.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sys_domain.h>
#include <sys/sysctl.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <syslog.h>
#include <unistd.h>

#define SUBNET      "192.168.99.0/24"
#define REQUEST     "OPEN " SUBNET "\n"
#define PUBLIC_SOCKET "/var/run/org.openbts.net.sock"
#define ANCHOR      "com.apple/openbts"
#define PF_FILE     "/var/run/org.openbts.net.pf"
#define SOCKET_NAME "Listeners"

static volatile sig_atomic_t stop_requested;

static void on_signal(int sig) { (void) sig; stop_requested = 1; }

static void say(const char *fmt, ...)
{
	char line[300];
	va_list ap;
	va_start(ap, fmt);
	vsnprintf(line, sizeof(line), fmt, ap);
	va_end(ap);
	syslog(LOG_NOTICE, "%s", line);
	if (isatty(2)) fprintf(stderr, "%s\n", line);
}

/* ---------------------------------------------------------------- rules (pure: used by --plan too) */

/* Destinations a phone must never reach through the cell: the Mac's own networks and addresses. */
static const char *BLOCKED_NETS =
	"10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, "
	"192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 224.0.0.0/3";

/* "block ... to { addr, addr }" for each address the Mac itself has (they can be public). */
static void own_block_rule(char *out, size_t size, const char *utun, const char *own_addrs)
{
	if (own_addrs[0])
		snprintf(out, size, "block drop in quick on %s inet from " SUBNET " to { %s }\n", utun, own_addrs);
	else
		out[0] = 0;
}

static int valid_name(const char *name)
{
	size_t n = strlen(name);
	if (n == 0 || n >= IFNAMSIZ) return 0;
	for (size_t i = 0; i < n; i++)
		if (!((name[i] >= 'a' && name[i] <= 'z') || (name[i] >= '0' && name[i] <= '9'))) return 0;
	return 1;
}

static void build_rules(char *out, size_t size, const char *egress, const char *utun, const char *own_addrs)
{
	char own[600];
	own_block_rule(own, sizeof(own), utun, own_addrs);
	snprintf(out, size,
		"nat on %s inet from " SUBNET " to any -> (%s)\n"
		"block drop in quick on %s inet from ! " SUBNET " to any\n"
		"block drop in quick on %s inet from " SUBNET " to { %s }\n"
		"%s"
		"pass in quick on %s inet from " SUBNET " to any keep state\n",
		egress, egress, utun, utun, BLOCKED_NETS, own, utun);
}

/* ---------------------------------------------------------------- running other programs */

/* Runs path with fixed arguments (no shell). Standard input is `input` if given. The program's
 * output (both streams) is copied to out. Returns its exit status, or -1. */
static int run(const char *path, char *const argv[], const char *input, char *out, size_t outsize)
{
	int to_child[2] = {-1, -1}, from_child[2];
	if (pipe(from_child) < 0) return -1;
	if (input && pipe(to_child) < 0) return -1;
	pid_t pid = fork();
	if (pid < 0) return -1;
	if (pid == 0) {
		if (input) dup2(to_child[0], 0); else { int n = open("/dev/null", O_RDONLY); dup2(n, 0); }
		dup2(from_child[1], 1);
		dup2(from_child[1], 2);
		for (int fd = 3; fd < 256; fd++) close(fd);
		execv(path, argv);
		_exit(127);
	}
	close(from_child[1]);
	if (input) {
		close(to_child[0]);
		size_t left = strlen(input);
		const char *p = input;
		while (left > 0) {
			ssize_t n = write(to_child[1], p, left);
			if (n <= 0) break;
			p += n; left -= (size_t) n;
		}
		close(to_child[1]);
	}
	size_t have = 0;
	char scratch[512];
	ssize_t n;
	while ((n = read(from_child[0], scratch, sizeof(scratch))) > 0) {
		if (out && have + 1 < outsize) {
			size_t take = (size_t) n < outsize - 1 - have ? (size_t) n : outsize - 1 - have;
			memcpy(out + have, scratch, take);
			have += take;
		}
	}
	close(from_child[0]);
	if (out) out[have] = 0;
	int status = 0;
	waitpid(pid, &status, 0);
	return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

/* ---------------------------------------------------------------- the session */

struct session {
	int utun_fd;
	char utun[IFNAMSIZ];
	char egress[IFNAMSIZ];
	int forwarding_before;
	int forwarding_changed;
	int route_added;
	int pf_loaded;
	char pf_token[40];
};

static int create_utun(struct session *s)
{
	int fd = socket(PF_SYSTEM, SOCK_DGRAM, SYSPROTO_CONTROL);
	if (fd < 0) return -1;
	struct ctl_info info;
	memset(&info, 0, sizeof(info));
	strlcpy(info.ctl_name, UTUN_CONTROL_NAME, sizeof(info.ctl_name));
	if (ioctl(fd, CTLIOCGINFO, &info) < 0) { close(fd); return -1; }
	struct sockaddr_ctl sc;
	memset(&sc, 0, sizeof(sc));
	sc.sc_len = sizeof(sc);
	sc.sc_family = AF_SYSTEM;
	sc.ss_sysaddr = AF_SYS_CONTROL;
	sc.sc_id = info.ctl_id;
	sc.sc_unit = 0;
	if (connect(fd, (struct sockaddr *) &sc, sizeof(sc)) < 0) { close(fd); return -1; }
	socklen_t len = sizeof(s->utun);
	if (getsockopt(fd, SYSPROTO_CONTROL, UTUN_OPT_IFNAME, s->utun, &len) < 0) { close(fd); return -1; }
	fcntl(fd, F_SETFD, FD_CLOEXEC);
	return fd;
}

/* The interface the Mac reaches the internet through, from "route get default". */
static int find_egress(char *egress, size_t size)
{
	char out[1024];
	char *const argv[] = {"route", "-n", "get", "default", NULL};
	if (run("/sbin/route", argv, NULL, out, sizeof(out)) != 0) return -1;
	char *p = strstr(out, "interface:");
	if (!p) return -1;
	p += strlen("interface:");
	while (*p == ' ') p++;
	size_t n = strcspn(p, " \t\r\n");
	if (n == 0 || n >= size) return -1;
	memcpy(egress, p, n);
	egress[n] = 0;
	return valid_name(egress) && strncmp(egress, "utun", 4) != 0 ? 0 : -1;
}

/* Every IPv4 address the Mac has, "a.b.c.d, e.f.g.h", so the phones cannot reach the Mac itself. */
static void own_addresses(char *out, size_t size)
{
	out[0] = 0;
	struct ifaddrs *list = NULL, *a;
	if (getifaddrs(&list) < 0) return;
	for (a = list; a; a = a->ifa_next) {
		if (!a->ifa_addr || a->ifa_addr->sa_family != AF_INET) continue;
		char text[INET_ADDRSTRLEN];
		struct sockaddr_in *in = (struct sockaddr_in *) a->ifa_addr;
		if (!inet_ntop(AF_INET, &in->sin_addr, text, sizeof(text))) continue;
		/* each address once (an interface can have the same one as another) */
		size_t l = strlen(text);
		int seen = 0;
		for (const char *f = out; (f = strstr(f, text)) != NULL; f += l)
			if ((f == out || f[-1] == ' ') && (f[l] == 0 || f[l] == ',')) seen = 1;
		if (seen) continue;
		if (strlen(out) + strlen(text) + 3 >= size) break;
		if (out[0]) strcat(out, ", ");
		strcat(out, text);
	}
	freeifaddrs(list);
}

static void teardown(struct session *s)
{
	char out[256];
	if (s->pf_loaded) {
		char *const flush[] = {"pfctl", "-a", ANCHOR, "-F", "all", NULL};
		run("/sbin/pfctl", flush, NULL, out, sizeof(out));
		if (s->pf_token[0]) {
			char *const release[] = {"pfctl", "-X", s->pf_token, NULL};
			run("/sbin/pfctl", release, NULL, out, sizeof(out));
		}
		unlink(PF_FILE);
		s->pf_loaded = 0;
	}
	if (s->route_added) {
		char *const del[] = {"route", "-n", "delete", "-net", SUBNET, NULL};
		run("/sbin/route", del, NULL, out, sizeof(out));
		s->route_added = 0;
	}
	if (s->utun_fd >= 0) { close(s->utun_fd); s->utun_fd = -1; }
	if (s->forwarding_changed) {
		sysctlbyname("net.inet.ip.forwarding", NULL, NULL, &s->forwarding_before, sizeof(int));
		s->forwarding_changed = 0;
	}
}

static const char *setup(struct session *s)
{
	char out[512];
	memset(s, 0, sizeof(*s));
	s->utun_fd = -1;

	if (find_egress(s->egress, sizeof(s->egress)) < 0) return "no network connection to share";

	/* a crash can leave the rules of a previous session behind */
	char *const flush[] = {"pfctl", "-a", ANCHOR, "-F", "all", NULL};
	run("/sbin/pfctl", flush, NULL, out, sizeof(out));

	s->utun_fd = create_utun(s);
	if (s->utun_fd < 0) return "could not create the utun interface";

	char *const up[] = {"ifconfig", s->utun, "inet", "192.0.2.1", "192.0.2.2", "up", NULL};
	if (run("/sbin/ifconfig", up, NULL, out, sizeof(out)) != 0) { teardown(s); return "ifconfig failed"; }
	char *const add[] = {"route", "-n", "add", "-net", SUBNET, "-interface", s->utun, NULL};
	if (run("/sbin/route", add, NULL, out, sizeof(out)) != 0) { teardown(s); return "route failed"; }
	s->route_added = 1;

	size_t size = sizeof(s->forwarding_before);
	int one = 1;
	if (sysctlbyname("net.inet.ip.forwarding", &s->forwarding_before, &size, &one, sizeof(one)) < 0) {
		teardown(s);
		return "could not turn on forwarding";
	}
	s->forwarding_changed = 1;

	char own[500], rules[2048];
	own_addresses(own, sizeof(own));
	build_rules(rules, sizeof(rules), s->egress, s->utun, own);
	int fd = open(PF_FILE, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
	if (fd < 0) { teardown(s); return "could not write the pf rules"; }
	size_t left = strlen(rules);
	const char *p = rules;
	while (left > 0) {
		ssize_t n = write(fd, p, left);
		if (n <= 0) break;
		p += n; left -= (size_t) n;
	}
	close(fd);
	s->pf_loaded = 1;		/* from here teardown flushes the anchor */

	char *const enable[] = {"pfctl", "-E", NULL};
	run("/sbin/pfctl", enable, NULL, out, sizeof(out));
	char *t = strstr(out, "Token : ");
	if (t) {
		t += strlen("Token : ");
		size_t n = strspn(t, "0123456789");
		if (n > 0 && n < sizeof(s->pf_token)) { memcpy(s->pf_token, t, n); s->pf_token[n] = 0; }
	}
	char *const load[] = {"pfctl", "-a", ANCHOR, "-f", PF_FILE, NULL};
	if (run("/sbin/pfctl", load, NULL, out, sizeof(out)) != 0) {
		say("pfctl: %s", out);
		teardown(s);
		return "could not load the NAT rules";
	}
	return NULL;
}

static int send_fd(int sock, int fd, const char *text)
{
	struct iovec iov = {(void *) text, strlen(text)};
	char control[CMSG_SPACE(sizeof(int))];
	memset(control, 0, sizeof(control));
	struct msghdr msg;
	memset(&msg, 0, sizeof(msg));
	msg.msg_iov = &iov;
	msg.msg_iovlen = 1;
	if (fd >= 0) {
		msg.msg_control = control;
		msg.msg_controllen = sizeof(control);
		struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
		c->cmsg_level = SOL_SOCKET;
		c->cmsg_type = SCM_RIGHTS;
		c->cmsg_len = CMSG_LEN(sizeof(int));
		memcpy(CMSG_DATA(c), &fd, sizeof(int));
	}
	return sendmsg(sock, &msg, 0) < 0 ? -1 : 0;
}

static void reply_error(int client, const char *why)
{
	char text[200];
	snprintf(text, sizeof(text), "ERR %s\n", why);
	send_fd(client, -1, text);
}

static void serve(int client, uid_t owner)
{
	uid_t uid;
	gid_t gid;
	if (getpeereid(client, &uid, &gid) < 0 || uid != owner) {
		say("refused a caller that is not the owner (uid %d)", (int) uid);
		reply_error(client, "not allowed");
		return;
	}
	char request[64];
	struct pollfd pfd = {client, POLLIN, 0};
	if (poll(&pfd, 1, 5000) <= 0) { reply_error(client, "no request"); return; }
	ssize_t n = recv(client, request, sizeof(request) - 1, 0);
	if (n <= 0) return;
	request[n] = 0;
	if (strcmp(request, REQUEST) != 0) {
		say("refused a request that is not exactly OPEN " SUBNET);
		reply_error(client, "bad request");
		return;
	}
	struct session s;
	const char *problem = setup(&s);
	if (problem) {
		say("mobile data not started: %s (%s)", problem, strerror(errno));
		reply_error(client, problem);
		return;
	}
	char text[100];
	snprintf(text, sizeof(text), "OK %s via %s\n", s.utun, s.egress);
	say("mobile data up: %s via %s for uid %d", s.utun, s.egress, (int) uid);
	if (send_fd(client, s.utun_fd, text) < 0) { teardown(&s); return; }

	/* the cell holds the connection open for as long as it wants mobile data */
	while (!stop_requested) {
		struct pollfd w = {client, POLLIN, 0};
		int r = poll(&w, 1, 1000);
		if (r > 0) {
			char c;
			ssize_t got = recv(client, &c, 1, 0);
			if (got <= 0) break;
		}
	}
	teardown(&s);
	say("mobile data down");
}

/* ---------------------------------------------------------------- sockets */

static int listen_here(const char *path)
{
	int fd = socket(AF_UNIX, SOCK_STREAM, 0);
	struct sockaddr_un sa;
	memset(&sa, 0, sizeof(sa));
	sa.sun_family = AF_UNIX;
	if (strlen(path) >= sizeof(sa.sun_path)) return -1;
	strcpy(sa.sun_path, path);
	unlink(path);
	mode_t old = umask(0177);
	int bound = bind(fd, (struct sockaddr *) &sa, sizeof(sa));
	umask(old);
	if (bound < 0 || listen(fd, 1) < 0) return -1;
	return fd;
}

static int launchd_socket(void)
{
	int *fds = NULL;
	size_t count = 0;
	if (launch_activate_socket(SOCKET_NAME, &fds, &count) != 0 || count < 1) return -1;
	int fd = fds[0];
	free(fds);
	return fd;
}

/* Who may use the socket: whoever owns it on disk.  For a socket we bound ourselves (--listen) its
 * own name says where that is.  launchd binds in a private directory and reports that path instead
 * of the one in the plist, so in launchd mode look at the fixed public path, which sits in a
 * directory only root can change. */
static uid_t socket_owner(int listener, int launchd_mode)
{
	struct stat st;
	if (launchd_mode) {
		if (lstat(PUBLIC_SOCKET, &st) < 0 || !S_ISSOCK(st.st_mode) || (st.st_mode & 077) != 0) return (uid_t) -1;
		return st.st_uid;
	}
	struct sockaddr_un sa;
	socklen_t len = sizeof(sa);
	memset(&sa, 0, sizeof(sa));
	if (getsockname(listener, (struct sockaddr *) &sa, &len) < 0 || stat(sa.sun_path, &st) < 0) return (uid_t) -1;
	return st.st_uid;
}

int main(int argc, char **argv)
{
	if (argc == 4 && strcmp(argv[1], "--plan") == 0) {
		if (!valid_name(argv[2]) || !valid_name(argv[3])) { fprintf(stderr, "bad interface name\n"); return 2; }
		char own[500], rules[2048];
		own_addresses(own, sizeof(own));
		build_rules(rules, sizeof(rules), argv[2], argv[3], own);
		printf("# commands, in order\n"
		       "ifconfig %s inet 192.0.2.1 192.0.2.2 up\n"
		       "route -n add -net " SUBNET " -interface %s\n"
		       "sysctl net.inet.ip.forwarding=1\n"
		       "pfctl -E\n"
		       "pfctl -a " ANCHOR " -f " PF_FILE "\n"
		       "# at the end, in order\n"
		       "pfctl -a " ANCHOR " -F all\npfctl -X <token>\nroute -n delete -net " SUBNET "\n"
		       "close the utun; sysctl net.inet.ip.forwarding=<previous>\n"
		       "# " PF_FILE "\n%s", argv[3], argv[3], rules);
		return 0;
	}

	openlog("openbts-net", LOG_PID, LOG_DAEMON);
	signal(SIGPIPE, SIG_IGN);
	struct sigaction sa;
	memset(&sa, 0, sizeof(sa));
	sa.sa_handler = on_signal;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);

	int listener;
	if (argc == 3 && strcmp(argv[1], "--listen") == 0) listener = listen_here(argv[2]);
	else if (argc == 1) listener = launchd_socket();
	else { fprintf(stderr, "usage: openbts-net   (started by launchd)\n"); return 2; }
	if (listener < 0) { say("no socket to listen on"); return 1; }

	uid_t owner = socket_owner(listener, argc == 1);
	if (owner == (uid_t) -1) { say("cannot tell who owns the socket"); return 1; }

	/* one connection at a time; leave when it is over so nothing stays running as root */
	struct pollfd w = {listener, POLLIN, 0};
	while (!stop_requested) {
		if (poll(&w, 1, 1000) <= 0) continue;
		int client = accept(listener, NULL, NULL);
		if (client < 0) continue;
		serve(client, owner);
		close(client);
		if (argc == 1) break;
	}
	return 0;
}
