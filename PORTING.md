# OpenBTS on macOS (Apple Silicon)

OpenBTS, its transceiver, `sipauthserve` (subscriberRegistry) and `smqueue` build and run on
macOS 27/arm64 against Homebrew's UHD, oRTP, libosip and ZeroMQ. This file records how to build and
run it, what changed, and **what has and has not been tested** — nothing here has been run against
a real SDR or a phone yet.

## Quick start

```
./preinstall-macos.sh                 # brew deps, liba53, sipauthserve, smqueue, OpenBTS (nothing needs root but one `sudo mkdir /opt/openbts`)
sudo gmake install                    # OpenBTS + transceiver into /opt/openbts/OpenBTS, launchd plists
package/macos/setup-db.sh             # the three config databases
```

Without a radio, OpenBTS can still run: `OPENBTS_FILESINK=/tmp/cell ./OpenBTS` makes the transceiver
write the downlink to `/tmp/cell.cf32` (+ `/tmp/cell.json`) and transmit nothing.

Manual build: `./autogen.sh && ./configure --with-uhd && gmake -j"$(sysctl -n hw.ncpu)"`. Use `gmake`:
Apple's `/usr/bin/make` is 3.81 and garbles parallel output.

## Layout

Linux keeps its FHS paths. On macOS `/` is read-only and `/etc/init`, rsyslog and logrotate do not
exist, so everything is under the prefix (default `/opt/openbts`):

| what | Linux | macOS | configure option |
|---|---|---|---|
| binaries, `transceiver` | `/OpenBTS` | `/opt/openbts/OpenBTS` | `--with-openbts-root` |
| config databases | `/etc/OpenBTS` | `/opt/openbts/etc/OpenBTS` | `--with-config-dir` |
| reporting databases | `/var/run` | `/opt/openbts/var/run/openbts` | `--with-run-dir` |
| stats DB, logs | `/var/log` | `/opt/openbts/var/log` | `--with-log-dir` |
| smqueue CDR | `/var/lib/OpenBTS` | `/opt/openbts/var/lib/OpenBTS` | `--with-lib-dir` |
| subscriber registry | `/var/lib/asterisk/sqlite3dir/sqlite3.db` | `/opt/openbts/var/lib/OpenBTS/sqlite3.db` | `--with-subscriber-db` |

The values reach the C++ as `-DOPENBTS_*_DIR`; `CommonLibs/OpenBTSPaths.h` holds the Linux defaults
for any build that doesn't pass them. `OpenBTSConfigFile`, `SIPAuthServeConfigFile` and
`SMQueueConfigFile` still override each daemon's config database at run time.

OpenBTS starts `./transceiver` relative to its working directory, so run it from the install
directory (the launchd plist does). It does not stop the transceiver when it exits (Linux's Upstart
`post-stop` kills it); launchd kills the whole process group, but when running by hand a stray
`transceiver` keeps UDP ports 5700–5802 and the next start fails with `bind(port 5800) failed`.

Logs: OpenBTS logs through `syslog`, which macOS keeps in the unified log:
`log stream --predicate 'process == "OpenBTS"'`. The launchd plists also capture stdout/stderr in
`/opt/openbts/var/log`; `package/macos/newsyslog.openbts.conf` rotates them.

## launchd

`sudo gmake install` writes `/Library/LaunchDaemons/org.openbts.{openbts,sipauthserve,smqueue}.plist`
(templates in `package/macos/`, with the layout filled in).

```
sudo launchctl bootstrap system /Library/LaunchDaemons/org.openbts.sipauthserve.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/org.openbts.smqueue.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/org.openbts.openbts.plist
launchctl print system/org.openbts.openbts
```

## GPRS

`SGSNGGSN/iputils.cpp` creates a `utunN` interface (kernel control socket, root required), gives it
a placeholder point-to-point address from TEST-NET-1 and routes the MS subnet to it, and enables
`net.inet.ip.forwarding`. utun, unlike Linux `IFF_NO_PI`, prefixes every packet with a 4-byte address
family; `ip_tun_read`/`ip_tun_write` add and strip it and drop non-IPv4 packets (the kernel sends IPv6
neighbour discovery to any new interface). `GGSN.TunName` is ignored — the kernel picks the unit.

To reach the internet, load the pf anchor (`apps/pf.openbts.conf`, installed into the config dir) as
described in its header, including the one-time `nat-anchor "com.openbts"` line in `/etc/pf.conf`.

## Real-time behaviour

- The transceiver's receive thread calls UHD's `set_thread_priority_safe()` and then a Mach
  time-constraint policy (`setRealtimeThread()` in CommonLibs: 4.615 ms period, 1.5 ms computation,
  4 ms constraint). No privileges needed. `OPENBTS_NO_REALTIME=1` disables it.
- GGSN threads use `QOS_CLASS_USER_INTERACTIVE` instead of `SCHED_FIFO`, which macOS won't grant.
- **No NEON port.** `convolve.c`/`convert.c` run their scalar paths on arm64 (the SSE paths are
  x86-only). With the file sink the transceiver used about 4–11 % of one core, with no zero-filled
  samples and 3 late writes in 15 s. That excludes real uplink-burst demodulation, so re-check with
  hardware before ruling NEON out.

## What changed

- **Build system:** Homebrew prefix probing; `zmq.hpp` checked as C++; a real liba53 link test (the
  old one looked for `_init`, which exists in every ELF `.so`); oRTP found as a framework (Homebrew
  ships only `ortp.framework`) via `$(ORTP_LIBS)`; the oRTP version probe no longer uses GCC-only
  `-I=` so `ORTP_NEW_API` is now defined; `-std=gnu++17` pinned; `-lcoredumper` only on Linux.
- **CommonLibs** (fork, `macos` branch): `Utils.h` no longer re-exports all of `std::` through
  `using namespace Utils` (that made `complex` and `bind` ambiguous); `pthread_mutex_timedlock`
  emulation; page-aligned thread stacks; `gettid`; coredumper and pid-file fallbacks;
  `Interthread.h` `size()` really takes its lock (it declared a variable instead).
- **Transceiver/GPRS:** `::complex`, `posix_memalign`, `<malloc.h>`, the BSD-compatible `iphdr`/`tcphdr`/
  `udphdr` in `SGSNGGSN/ipcompat.h` (with `static_assert`s on the wire layout), the oRTP/bctoolbox log
  callback signature, and two dangling `getStr(...).c_str()` pointers in `miniggsn.cpp`.
- **Sibling projects** (forks, `macos` branches): `liba53` builds a `.dylib`; `subscriberRegistry` and
  `smqueue` get the same configure/layout changes, `::bind`, and smqueue replaces POSIX message
  queues (absent on macOS) with `PortableMQueue`.

## Tested / not tested

Tested on this machine (macOS 27.2, arm64, no root, no SDR):

- clean `autoreconf` → `configure --with-uhd` → `gmake` of OpenBTS, `subscriberRegistry`, `smqueue`;
- `liba53` `.dylib` build and its exported symbol;
- `setup-db.sh` for a custom prefix; OpenBTS starting from that layout with the file-sink
  transceiver, answering `version`, `config` and `uptime` on its CLI;
- `ip_tun_read`/`ip_tun_write` framing and `ip_findmyaddr` against a socketpair / `ifconfig`;
- `setRealtimeThread()` applying the policy (mean timer lateness 1.41 ms → 0.01 ms on an idle
  machine).

**Not tested** (needs root, hardware or a phone — please try these):

- creating the real utun, the `ifconfig`/`route` calls, forwarding and the pf NAT rule;
- `sudo gmake install`, the launchd plists, `newsyslog`;
- a USRP: `uhd_usrp_probe`, running OpenBTS against it, timing under real uplink load;
- a phone attaching, a call or SMS through `sipauthserve`/`smqueue`;
- Linux: the Linux branches are unchanged in intent and the layout defaults were checked in
  isolation, but nothing was rebuilt on Linux.

RF: transmit only into a shielded enclosure or under a licence.
