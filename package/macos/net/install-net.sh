#!/bin/bash
#
# Mobile data for the cell, without running the cell as root.
#
#   package/macos/net/install-net.sh              # build and install (asks for your password)
#   package/macos/net/install-net.sh --uninstall  # take it all away again
#
# Run this as yourself, not with sudo: it builds as you and uses sudo only for the few commands
# that need root. What it puts on the Mac:
#
#   /Library/PrivilegedHelperTools/org.openbts.net   the helper (root-owned)
#   /Library/LaunchDaemons/org.openbts.net.plist     launchd listens on a socket that only YOU can open
#                                                    (/var/run/org.openbts.net.sock) and starts the
#                                                    helper when the cell connects; it ends when the
#                                                    cell lets go.
#
# While mobile data is on, the helper makes a utun interface, routes 192.168.99.0/24 to it, turns on
# IPv4 forwarding and loads NAT and blocking rules into the pf anchor "com.apple/openbts" (your
# /etc/pf.conf is not edited). It puts everything back when the cell stops.

set -euo pipefail

[ "$(uname)" = "Darwin" ] || { echo "install-net.sh is for macOS" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || { echo "Run this as yourself, not with sudo; it asks for your password when it needs it." >&2; exit 1; }

HERE=$(cd "$(dirname "$0")" && pwd)
HELPER=/Library/PrivilegedHelperTools/org.openbts.net
PLIST=/Library/LaunchDaemons/org.openbts.net.plist
SOCKET=/var/run/org.openbts.net.sock

if [ "${1:-}" = "--uninstall" ]; then
	sudo launchctl bootout system/org.openbts.net 2>/dev/null || true
	sudo pfctl -a com.apple/openbts -F all 2>/dev/null || true
	sudo rm -f "$PLIST" "$HELPER" "$SOCKET" /var/run/org.openbts.net.pf
	echo "Removed the mobile data helper."
	exit 0
fi

[ -z "${1:-}" ] || { echo "usage: install-net.sh [--uninstall]" >&2; exit 1; }
command -v clang >/dev/null || { echo "clang is missing: xcode-select --install" >&2; exit 1; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
clang -Wall -Wextra -O2 -o "$WORK/org.openbts.net" "$HERE/openbts-net.c"
# the rules it would use here, as a last look before it gets root
echo "---- what the helper will do on this Mac ----"
EGRESS=$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')
"$WORK/org.openbts.net" --plan "${EGRESS:-en0}" utun9 | sed 's/^/    /'
echo "----------------------------------------------"

UID_NOW=$(id -u)
sed "s/__UID__/$UID_NOW/" "$HERE/org.openbts.net.plist.template" > "$WORK/org.openbts.net.plist"
plutil -lint "$WORK/org.openbts.net.plist" >/dev/null

sudo launchctl bootout system/org.openbts.net 2>/dev/null || true
sudo mkdir -p /Library/PrivilegedHelperTools
sudo install -o root -g wheel -m 755 "$WORK/org.openbts.net" "$HELPER"
sudo install -o root -g wheel -m 644 "$WORK/org.openbts.net.plist" "$PLIST"
sudo launchctl bootstrap system "$PLIST"

for _ in 1 2 3 4 5; do [ -S "$SOCKET" ] && break; sleep 1; done
if [ -S "$SOCKET" ]; then
	echo "Installed. Socket $SOCKET belongs to uid $UID_NOW."
	echo "Switch \"Mobile data\" on in the cell's web page, then start the cell."
else
	echo "Installed, but $SOCKET did not appear: sudo launchctl print system/org.openbts.net" >&2
	exit 1
fi
