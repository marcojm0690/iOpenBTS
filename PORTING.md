# iOpenBTS on macOS (Apple Silicon)

OpenBTS, its transceiver, `sipauthserve` (subscriberRegistry) and `smqueue` build and run on
macOS 27/arm64 against Homebrew's UHD, oRTP, libosip and ZeroMQ. This file records how to build and
run it, what changed, and **what has and has not been tested** — nothing here has been run against
a real SDR or a phone yet.

## Quick start

```
./preinstall.sh                 # brew deps, liba53, sipauthserve, smqueue, OpenBTS (nothing needs root but one `sudo mkdir /opt/openbts`)
sudo gmake install                    # OpenBTS + transceiver into /opt/openbts/OpenBTS, launchd plists
package/macos/setup-db.sh             # the three config databases
```

Without a radio, OpenBTS can still run: `OPENBTS_FILESINK=/tmp/cell ./OpenBTS` makes the transceiver
write the downlink to `/tmp/cell.cf32` (+ `/tmp/cell.json`) and transmit nothing.

Manual build: `./autogen.sh && ./configure --with-uhd && gmake -j"$(sysctl -n hw.ncpu)"`. Use `gmake`:
Apple's `/usr/bin/make` is 3.81 and garbles parallel output.

## Layout

`/` is read-only on macOS, so everything is under the prefix (default `/opt/openbts`):

| what | default | configure option |
|---|---|---|
| binaries, `transceiver` | `/opt/openbts/OpenBTS` | `--with-openbts-root` |
| config databases | `/opt/openbts/etc/OpenBTS` | `--with-config-dir` |
| reporting databases | `/opt/openbts/var/run/openbts` | `--with-run-dir` |
| stats DB, logs | `/opt/openbts/var/log` | `--with-log-dir` |
| smqueue CDR | `/opt/openbts/var/lib/OpenBTS` | `--with-lib-dir` |
| subscriber registry | `/opt/openbts/var/lib/OpenBTS/sqlite3.db` | `--with-subscriber-db` |

The values reach the C++ as `-DOPENBTS_*_DIR`; `CommonLibs/OpenBTSPaths.h` holds the same defaults
for any build that doesn't pass them. `./configure` refuses to run on a non-Darwin host. `OpenBTSConfigFile`, `SIPAuthServeConfigFile` and
`SMQueueConfigFile` still override each daemon's config database at run time.

OpenBTS starts `./transceiver` relative to its working directory, so run it from the install
directory (the launchd plist does). It does not stop the transceiver when it exits; launchd kills
the whole process group, but when running by hand a stray
`transceiver` keeps UDP ports 5700–5802 and the next start fails with `bind(port 5800) failed`.

Logs: OpenBTS logs through `syslog`, which macOS keeps in the unified log:
`log stream --predicate 'process == "OpenBTS"'`. The launchd plists also capture stdout/stderr in
`/opt/openbts/var/log`; `package/macos/newsyslog.openbts.conf` rotates them.

## launchd

`sudo gmake install` writes `/Library/LaunchDaemons/org.openbts.{openbts,sipauthserve,smqueue}.plist`
(templates in `package/macos/`, with the layout filled in).

**FPGA image.** launchd does not read your shell profile. UHD must find the FPGA image that matches
the board, so the OpenBTS plist sets `UHD_IMAGES_DIR` (default `/opt/homebrew/share/uhd/images`).
Boards that are not genuine Ettus units need their own bitstream: install with
`sudo gmake install UHD_IMAGES_DIR=$HOME/.uhd/images` (a make variable survives `sudo`). Without it the
transceiver fails with `UHD make failed` right after "Loading FPGA image" and launchd restarts it forever.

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
- The transmit service thread and the transmit-queue thread get the same policy. Without it macOS
  delayed the transmit loop by up to ~70 ms, so bursts reached UHD after their deadline
  (underflow `U` / late `L` on the console).
- **Transmit latency defaults to 8 GSM frames on macOS** (3 elsewhere); override with
  `OPENBTS_TX_LATENCY_FRAMES=1..16`. The B2xx uses a fixed transmit window, so this is not adaptive.
  On a B210 over USB 3 it took underflow/late counts from roughly 25/120 to 3/14 per 40 s.
- `OPENBTS_UHD_STATS=1` prints, every 5 s, how far ahead of the newest received packet the transmit
  bursts are handed to UHD (min/avg margin, count of negative margins).
- This Mac drops USB data now and then even with no OpenBTS running: UHD's own `benchmark_rate`
  (duplex, 1.083 Msps) logged 4 overruns, 6 underruns and 124k dropped samples in 10 minutes. The
  transceiver therefore restarts the receive stream on a receive timeout (up to 5 in a row) instead
  of exiting; if the restart itself fails it exits with status 255 and OpenBTS (or launchd's
  `KeepAlive`) brings the stack back. It uses `_exit`, since `exit` raced the logger's static
  destructors and segfaulted.
- **Memory is wired.** A busy Mac compresses and swaps idle pages (this one had ~7.5 GB of swap in use),
  and a real-time thread that touches such a page waits for it. macOS has no `mlockall()`, so
  `startMemoryWiring()` (CommonLibs, called from OpenBTS and the transceiver) walks the address space,
  `mlock()`s the regions that hold real memory (up to 512 MB) and repeats every 10 s. Needs no
  privileges. `OPENBTS_NO_WIRE=1` turns it off. Two 10-minute B210 runs each, wiring off vs on:

  | | survived | U | L | negative TX bursts |
  |---|---|---|---|---|
  | off | 1 of 2 (died at 576 s) | 55, 20 | 308, 114 | 21, 6 |
  | on | 2 of 2 | 6, 5 | 56, 80 | 4, 26 |

  Small sample; the direction was the same both times.
- **Sanitizer builds.** `./configure --with-uhd --with-sanitizers` (use a separate copy of the tree) builds
  everything with AddressSanitizer and UBSan. Running it against the file sink and the B210 found and
  fixed: a one-past-the-end read of the trig tables (`sigProcLib.cpp`), a use-after-free at transceiver
  shutdown, a 32 KB thread stack that overflowed (now 512 KB), a negative left shift, an out-of-range
  `(char)` conversion, and a misaligned `gethostbyname` result (now `getaddrinfo`). After the fixes, a
  file-sink run, a 5-minute B210 run and the CommonLibs unit tests (except `ThreadTest`, an unbounded stress
  test, and `SelfDetectTest`/`UnixSignalTest`) report nothing.
- GGSN threads use `QOS_CLASS_USER_INTERACTIVE` instead of `SCHED_FIFO`, which macOS won't grant.
- **No NEON port.** `convolve.c`/`convert.c` run their scalar paths on arm64 (the SSE paths are
  x86-only). With the file sink the transceiver used about 4–11 % of one core, with no zero-filled
  samples and 3 late writes in 15 s. That excludes real uplink-burst demodulation, so re-check with
  hardware before ruling NEON out.

## What changed

This is a macOS-only tree: the Linux packaging (Debian/RPM, Upstart, rsyslog, logrotate, iptables),
`libcoredumper`, the Linux tun device, `/proc` writes and `SCHED_FIFO` paths were removed.

- **Build system:** Homebrew prefix probing; `zmq.hpp` checked as C++; a real liba53 link test (the
  old one looked for `_init`, which exists in every ELF `.so`); oRTP found as a framework (Homebrew
  ships only `ortp.framework`) via `$(ORTP_LIBS)`; the oRTP version probe no longer uses GCC-only
  `-I=` so `ORTP_NEW_API` is now defined; `-std=gnu++17` pinned; no `-lcoredumper`.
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

Tested with a USRP B210 (USB 3, UHD 4.11, into a dummy load, no root, scratch prefix):

- `uhd_find_devices` / `uhd_usrp_probe`, receive-only capture, 60 s duplex `benchmark_rate` clean and
  10 min with the drops described above;
- sipauthserve + smqueue + OpenBTS + transceiver all up; the cell broadcasts SI1-6 (MCC 001, MNC 01,
  ARFCN 51, 945.2 MHz); CLI `noise`, `sysinfo`, `tmsis`, `calls`, `chans` answer;
- stability: a **1-hour soak** of sipauthserve + smqueue + OpenBTS + transceiver on the B210 (release
  build, wiring on, 8-frame latency) ran with no exit, 1 underflow, 10 late bursts, no negative transmit
  margins and no stream restarts. Before the memory and shutdown fixes the transceiver died after 10 s to
  4.5 min. The ~120 s-periodic USB stalls seen earlier did not recur in that hour, so they were not
  root-caused.
- **4-hour soak: not achieved.** Three attempts on a busy workstation (load average 40-58 from VS Code,
  Node, WindowServer, iPhone Mirroring, Spotlight) each ended in a USB-layer failure, and each one exposed
  a crash path that is now handled:
  1. 69 min: a ~1 s USB stall timed out receive (restarted) and then transmit (was fatal). Transmit
     send timeouts now drop the burst and re-align, up to 5 in a row. OpenBTS then segfaulted in
     `exit()` (static destructors vs. a reading thread); it now flushes and `_exit`s.
  2. 42 min: UHD threw `std::runtime_error: recv buffer smaller than vrt packet offset` (truncated USB
     packet). Receive exceptions are now caught and restart the stream.
  3. 10 min: `LIBUSB_TRANSFER_ERROR` on receive, then the stream restart's control write failed
     inside UHD and a UHD destructor threw, so `std::terminate` ran. This cannot be caught in-process.
  The process fails fast (status 6 or 255); OpenBTS exits and launchd's `KeepAlive` is the recovery.
  A stale pid file used to block that restart (the pid file was only removed by `atexit`); a pid file
  whose process is gone is now treated as stale, and the transceiver-exit path removes it.
  4. On a quieter host (load ~8, swap 7.9 of 9 GB, nothing but Wireshark running) the same build lasted
     **108 min**: five receive restarts and one transmit re-alignment were absorbed, then the same
     `LIBUSB_ERROR_OTHER` inside UHD's stream restart ended in `std::terminate`. So host load shortens
     the time to failure but does not explain it; suspect the link (clone board, cable, port, hub).
  Treat the 1-hour clean run as "quiet host" behaviour; no run has passed 2 h.
  For a real cell, use a dedicated Mac, a direct USB 3 port and a short good cable, and rely on launchd.

**launchd, tested without root.** `gmake install DESTDIR=<scratch>` stages the whole tree and the plists
pass `plutil -lint`. That check found that the plists were never filled in: `config.status` rewrites every
`@NAME@` in `Makefile.in`, including the ones inside the `sed` expression, so the substitution was a no-op.
The templates now use `__NAME__` tokens. The three templates were then run as user LaunchAgents
(`launchctl bootstrap gui/$UID`, scratch prefix, real B210): the full stack came up in 38 s from a cold
radio, and a `kill -9` of the transceiver brought OpenBTS back in 6 s (OpenBTS exits, `KeepAlive`
restarts it, the stale-pid fix lets it start). A normal `bootout` removes the pid file. The system
LaunchDaemons (`/Library/LaunchDaemons`, `sudo launchctl bootstrap system ...`) use the same settings
but were not loaded.

**Hardware note.** The board used for testing is not a genuine Ettus B210. It is an Open Source SDR Lab
Artix-7 clone (EEPROM name `Custom_SDR_B210`) that needs its vendor FPGA bitstream; the stock Ettus
image fails on it. The receive stalls and USB errors above may be partly the clone's USB/FX3 path, so
repeat the soak on a genuine B2xx before blaming macOS.

**Subscribers.** `package/macos/add-subscriber.sh IMSI MSISDN [KI]` writes the same two rows as
NodeManager's "subscribers add" (`--list`, `--remove IMSI`). It was tested on a copy of the database.

**Not tested** (needs root, hardware or a phone — please try these):

- creating the real utun, the `ifconfig`/`route` calls, forwarding and the pf NAT rule;
- `sudo gmake install` itself and the system LaunchDaemons, `newsyslog`;
- timing under real uplink load (no handset was attached);
- a phone attaching, a call or SMS through `sipauthserve`/`smqueue`;


RF: transmit only into a shielded enclosure or under a licence.
