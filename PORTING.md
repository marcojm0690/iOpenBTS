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

## Web UI (no root)

`package/macos/ui/install-ui.sh` copies the built cell into `~/openbts` and creates
`~/Applications/OpenBTS.app`. It needs `brew install freeswitch` for calls (Homebrew has no Asterisk).
The app opens a page on `127.0.0.1:8765` that starts and stops the four daemons, restarts them as launchd would, and shows process state, noise level, USB stalls, the log and
the phones that contacted the cell; it also sets the cell name (`GSM.Identity.ShortName`), which a phone
receives when it registers. Start transmits at once, without asking. It needs the two daemons built in `deps/`. Mobile data needs the small root helper
described under GPRS below; without it the cell runs with GPRS off.

A phone is accepted only after **Allow** on its row (it writes the subscriber under the number you give);
others are refused with "PLMN not allowed". Allowed phones can text each other through `smqueue`, call
each other through FreeSWITCH, and dial 600 for an echo test. Closing the tab leaves the cell running; "Stop cell and quit" ends both.

A dummy load or its cabling can still leak enough for a nearby phone to try to register. The page lists
it as "other network"; treat that as a shielding fault.

The Mac is kept from idle sleep (`caffeinate -i`) while the cell is on; closing the lid still
sleeps it. FreeSWITCH shows "starting" until its SIP profile is up, seen 11 to 74 s after start.

## Texts

Fixed in the `smqueue` fork (`deps/smqueue`):

- macOS let the IPv6 socket claim the IPv4 port too, so the IPv4 bind failed and no reply or delivery
  could be sent to `127.0.0.1`: every text failed. The IPv6 socket is now `IPV6_V6ONLY`.
- The e-mail and HTTP gateways built shell commands from text sent by a phone, so a crafted text ran
  commands on the Mac. Both are removed; `SMS.HTTPGateway.*` and the "address@host message" form do nothing.
- UCS-2 texts (accents, other scripts, emoji) decode to UTF-8. A user-data header longer than the
  message is now refused instead of underflowing.

Tested offline with a script standing in for OpenBTS on IPv4: plain, UCS-2 and multi-part texts from
one subscriber to another arrive with the same coding and bytes, and a shell-style text runs nothing.
The previous binary fails the same test. **Not yet tested with a phone.**

`smqueue` and `sipauthserve` listen on all interfaces, not just loopback.

## Outside calls (SIP trunk)

The cell cannot join another operator itself; calls leave through a prepaid SIP-trunk account that
registers from the Mac (no port-forward). Fill in the **Outside line** form on the web page: provider
server, user, password, your provider number, TLS or not. The page writes `~/openbts/etc/OpenBTS/outside.json`
(0600; the password is never sent back to the page) and a second FreeSWITCH profile, `trunk` on port 5080,
with one registering gateway, `outside`. Logic and dialplan are in `package/macos/ui/outside.py`.

Rules, enforced in the generated dialplan:

- a phone calls out only after its **Outside calls** box is ticked; 8 digits (2-8 first) go out as `+506...`;
  `+`/`00` numbers (other countries) only when "Allow other countries" is on, off by default;
- emergency and short numbers, and premium prefixes (1900, 1976, 506900, 4470, 449, 88x, 979, ...), never
  reach the trunk; caller ID is forced to your provider number;
- one outside call at a time (`limit hash`), 30 minutes at most;
- the trunk offers the provider G.711 and the phone GSM/AMR (FreeSWITCH otherwise offers the trunk the
  phone's GSM);
- an incoming call to your number (or the registered user name) rings the one phone chosen on the page;
  the incoming context can only reach that phone, never the gateway, so the Mac cannot be used as a relay.
  A removed phone's permission and ring choice go with it, so a later phone with the same number does not inherit them.

Saving the form replaces the gateway in place; only a change of the profile itself (address, TLS) stops and
starts the profile, which ends a call in progress. FreeSWITCH now writes its own rotated log to
`~/openbts/freeswitch/log/` (started with `-nc` it prints nothing).

Tested offline, no radio (`package/macos/ui/test_outside.py`, 30 unit tests; `test_trunk.py`, three
FreeSWITCH instances on loopback standing in for OpenBTS, the cell's real generated config, and a provider
with digest authentication): registration, outbound and inbound calls with audio both ways and the codecs
above, every refusal above reaching the fake provider zero times, the time limit, wrong user then corrected
details, permissions through phone removal and number reuse, line off, no password in status or on disk
outside `outside.json` and the 0600 FreeSWITCH config. Not tested: TLS to a real provider, any real provider,
a call from a phone. Found on the way: FreeSWITCH does not apply a change if it answers slowly, and a
profile restart sent while the previous one is finishing is dropped; both are handled.

## Texts to other networks (SMS provider)

Texts to a number that is not a phone on the cell go to `package/macos/ui/sms_gateway.py`, which the
UI server runs on `127.0.0.1:5065`. The UI sets `SIP.GlobalRelay.IP/Port/ContentType` in `smqueue.db`
(`127.0.0.1`, 5065, `text/plain`) each time it starts the cell, so smqueue hands over every text it cannot
deliver locally. The gateway checks it and calls the provider's HTTPS API with Python's own HTTP client
(never a shell; redirects are not followed, so the login goes only where it was sent). Only Twilio is
written; another provider is another small class with `send()` and `fetch_inbound()`. The Twilio request
shapes come from its documentation and were **not** run against the real service.

Answers to smqueue: 200 sent; 403/404/413/400 refused (smqueue texts the reason back to the sender);
503 provider unreachable (smqueue tries again later; nothing is counted). Rules: the **Texts on** switch and
the per-phone **Outside texts** box; 8 national digits or `+`/`00` numbers only; other countries off by
default; premium prefixes blocked; at most 20 (adjustable, 1 to 200) texts per phone per day and 100 in all;
480 characters; a repeated request from smqueue is sent once. Incoming texts to your provider number are
polled every 30 s and handed to smqueue from the gateway's own port (which is how smqueue knows they came
from the relay) for the one phone chosen on the page; only texts newer than the moment the line was turned
on, at most 200 a day, from numbers that start with `+`. Replies from other people therefore arrive on that
one phone. The token is stored in `~/openbts/etc/OpenBTS/sms.json` (0600) and never sent back to the page.

Also fixed in the `smqueue` fork: the text sent back to a sender whose message was refused named the
destination with garbage bytes; the name is now copied before use.

Tested offline: `test_sms_gateway.py` (30 tests: gateway on loopback ports, a fake HTTPS provider with a
self-signed certificate, a fake smqueue; five deliberate breakages each make a test fail) and
`test_sms_e2e.py` (the real smqueue binary, the UI's own relay setup, the gateway, a fake provider and a stand-in
for OpenBTS: a ticked phone's text with accents reaches the provider; an unticked phone, another country and a
disabled gateway each get a reason text and reach nothing; a phone-to-phone text does not touch the gateway;
a text to our number reaches the chosen phone). Not tested: the real Twilio, a phone, a long-running poll.

## Voicemail, codes and cell broadcast

All three are generated by the web UI (`package/macos/ui/voicemail.py`, `ussd.py`, `openbts_ui.py`).

- **Voicemail.** FreeSWITCH loads `mod_voicemail`, `mod_sndfile` and `mod_say_en`. A phone that is busy, off,
  or does not answer within 25 s sends the caller to its mailbox (mailbox name = the phone's number, one per
  subscriber). A phone dials `700` to hear its own messages; no password is asked, and the dialplan only opens
  the mailbox of the number that called. Needs Homebrew's English prompts
  (`/opt/homebrew/opt/freeswitch/share/freeswitch/sounds`); without them the cell works as before, with no
  mailbox. The language files are reached through a `conf/lang` link to Homebrew's `etc/freeswitch/lang`.
  FreeSWITCH's preprocessor swallows the whole line that holds an `X-PRE-PROCESS include`, so the
  `<section name="languages">` tags must sit on their own lines (they did not, at first: "Open of languages
  and phrases failed").
  There is **no message-waiting notice**: the phone is not told a message arrived, the user has to dial 700.
- **USSD.** `SIP.Proxy.USSD` is set to `127.0.0.1:5066` when the cell starts; the UI runs a small SIP responder
  there. `*100#` answers with the phone's number, `*101#` with the cell's name and size, anything else with a
  short help line. OpenBTS passes no follow-up input, so there are no menus. Anything the phone sends is
  only looked up, never executed.
- **Cell broadcast.** `Control.SMSCB.Table` is set to an SQLite file under `var/run/openbts` when the
  "Broadcast" box is ticked (a cell restart is needed; it takes one signalling channel). The page sends with
  `cbs add -gs 1 -code N "text"` (OpenBTS' parser drops the text if more options are given), after
  `cbs clear`; text is limited to letters, digits and `. , : ! ? -`, 180 characters. Phones show it only when
  their cell broadcast setting is on.

**Tested:** voicemail through three FreeSWITCH instances on loopback (`test_trunk.py ... voicemail`: caller to a
busy and to a silent phone reaches the mailbox, a message is kept, `700` plays, only own mailbox, refused for
unknown callers); the USSD responder and generated XML (`test_ussd.py`, 14 tests); broadcast against a real
OpenBTS in file-sink mode (no radio): list, replace, refusal of hostile text.
**Not tested:** the USSD exchange between a real OpenBTS and the responder (the design follows
`SIP/SIPDialog.cpp`: the answer travels in a BYE); a phone showing a broadcast; voicemail audio over the air.
On a heavily loaded Mac FreeSWITCH runs several times slower than real time, so the greeting can take minutes in
the harness; at normal load it lasts about 15 s.

## GPRS

`SGSNGGSN/iputils.cpp` creates a `utunN` interface (kernel control socket, root required), gives it
a placeholder point-to-point address from TEST-NET-1 and routes the MS subnet to it, and enables
`net.inet.ip.forwarding`. utun, unlike Linux `IFF_NO_PI`, prefixes every packet with a 4-byte address
family; `ip_tun_read`/`ip_tun_write` add and strip it and drop non-IPv4 packets (the kernel sends IPv6
neighbour discovery to any new interface). `GGSN.TunName` is ignored — the kernel picks the unit.

### Mobile data without running the cell as root (web UI)

`package/macos/net/openbts-net.c` is a small root helper. `install-net.sh` (run as yourself; it uses `sudo`
for the root steps and `--uninstall` removes it) builds it, installs it as
`/Library/PrivilegedHelperTools/org.openbts.net` and adds a LaunchDaemon. launchd owns the socket
`/var/run/org.openbts.net.sock` (mode 0600, owned by the installing user) and starts the helper only when
the cell connects. For one connection the helper checks the request is exactly `OPEN 192.168.99.0/24`, makes a
utun, routes that subnet to it, turns on forwarding, loads NAT and blocking rules into the pf anchor
`com.apple/openbts` (so `/etc/pf.conf` is not edited) and passes the open utun to the cell over the socket
(`SCM_RIGHTS`). When the cell closes the connection or dies, the helper flushes the anchor, releases pf,
removes the route, closes the utun and restores forwarding, then exits. `iputils.cpp` `ip_tun_open` tries the
helper first when it is not root (or when `OPENBTS_NET_SOCKET` is set) and falls back to the old root path.
The pf rules stop phones reaching private ranges, link-local, loopback or any address the Mac itself has, and
anything spoofing another source. The web page's "Mobile data" switch sets `GPRS.Enable=1`,
`GGSN.Firewall.Enable=2` and `GGSN.DNS=1.1.1.1 8.8.8.8` at cell start, only if the helper's socket exists.

Found on the way: `miniggsn.cpp` kept `GGSN.Firewall.Enable` in a `bool`, so level 2 (block private ranges)
behaved as level 1.

Tested without root: the helper's rules and refusals (`package/macos/net/test_net.py`: `--plan`, pf syntax via
`pfctl -n`, a bad request, a hostile interface name, an owner-only socket), the switch in the UI
(`test_data.py`), and a real OpenBTS in file-sink mode taking a utun descriptor from a stand-in helper over
the socket. **Not tested (needs root, which I cannot use):** creating the utun, the route, forwarding, loading the
pf rules, the NAT itself, the cleanup, and a phone browsing.

Found on the first real run: launchd binds its socket in a private directory (`/var/run/com.apple.launchd.*/`)
and `getsockname` reports that path, so the helper could not stat it to find the owner, exited, and was restarted
every 10 s without ever answering the cell (`helper_tun_open: openbts-net did not answer`). In launchd mode the
helper now checks the fixed public path `/var/run/org.openbts.net.sock` instead (it must be a socket with no
group/other access). Reproduced with a throwaway user LaunchAgent; the fixed helper under the system launchd
is not yet confirmed. First run: install,
tick "Mobile data", start the cell, and from the phone open a page; on the Mac check
`sudo pfctl -a com.apple/openbts -s rules`, `-s nat`, `sysctl net.inet.ip.forwarding`, and that all of it is gone
after "Stop cell".

To reach the internet the old way, load the pf anchor (`apps/pf.openbts.conf`, installed into the config dir) as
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
