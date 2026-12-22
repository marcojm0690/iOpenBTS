#!/bin/bash
#
# Install a root-free copy of the built cell plus a double-clickable OpenBTS.app
# that opens a local web UI to start, stop and watch it.
#
#   package/macos/ui/install-ui.sh                  # into ~/openbts
#   PREFIX=/path package/macos/ui/install-ui.sh
#
# Build first (preinstall.sh, or: gmake here plus subscriberRegistry and smqueue
# in deps/). Re-run after a rebuild to update the copies. Existing config
# databases are kept. Mobile data (GPRS) needs a root helper: run package/macos/net/install-net.sh once.

set -euo pipefail

[ "$(uname)" = "Darwin" ] || { echo "install-ui.sh is for macOS" >&2; exit 1; }

HERE=$(cd "$(dirname "$0")" && pwd)
TOP=$(cd "$HERE/../../.." && pwd)
PREFIX=${PREFIX:-$HOME/openbts}
APP_DIR=${APP_DIR:-$HOME/Applications}

case "$PREFIX" in
	*[\ \'\"\$\`\\]*) echo "PREFIX must not contain spaces or quotes: $PREFIX" >&2; exit 1 ;;
esac

SIPAUTH=$TOP/deps/subscriberRegistry/apps/sipauthserve
SMQUEUE=$TOP/deps/smqueue/smqueue/smqueue
for f in "$TOP/apps/OpenBTS" "$TOP/apps/OpenBTSCLI" "$TOP/Transceiver52M/transceiver" "$SIPAUTH" "$SMQUEUE"; do
	[ -x "$f" ] || { echo "not built: $f" >&2; exit 1; }
done

[ -x /opt/homebrew/opt/freeswitch/bin/freeswitch ] || { echo "install FreeSWITCH first: brew install freeswitch" >&2; exit 1; }

if pgrep -f "^$PREFIX/(OpenBTS|sbin)/" >/dev/null; then
	echo "The cell is running from $PREFIX; stop it first." >&2
	exit 1
fi

mkdir -p "$PREFIX/OpenBTS" "$PREFIX/sbin" "$PREFIX/ui" "$PREFIX/var/log"

# Remove before copying: overwriting a signed binary in place makes macOS kill it.
put() {	# source, destination directory
	rm -f "$2/$(basename "$1")"
	cp "$1" "$2/"
}
put "$TOP/apps/OpenBTS" "$PREFIX/OpenBTS"
put "$TOP/apps/OpenBTSCLI" "$PREFIX/OpenBTS"
put "$TOP/Transceiver52M/transceiver" "$PREFIX/OpenBTS"
put "$SIPAUTH" "$PREFIX/sbin"
put "$SMQUEUE" "$PREFIX/sbin"
put "$HERE/openbts_ui.py" "$PREFIX/ui"
put "$HERE/outside.py" "$PREFIX/ui"
put "$HERE/sms_gateway.py" "$PREFIX/ui"
put "$HERE/ussd.py" "$PREFIX/ui"
put "$HERE/voicemail.py" "$PREFIX/ui"
put "$HERE/index.html" "$PREFIX/ui"
put "$TOP/package/macos/add-subscriber.sh" "$PREFIX/ui"

[ -f "$PREFIX/etc/OpenBTS/OpenBTS.db" ] || PREFIX="$PREFIX" "$TOP/package/macos/setup-db.sh"

# Refuse phones that were not allowed with "PLMN not allowed" (0x0B) instead of "unknown
# subscriber": a stranger's phone then leaves this network alone rather than retrying.
sqlite3 "$PREFIX/etc/OpenBTS/OpenBTS.db" "update config set valuestring='0x0B' where keystring in
	('Control.LUR.404RejectCause', 'Control.LUR.UnprovisionedRejectCause')"

APP=$APP_DIR/OpenBTS.app
mkdir -p "$APP/Contents/MacOS"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
	<key>CFBundleName</key><string>OpenBTS</string>
	<key>CFBundleIdentifier</key><string>org.openbts.ui</string>
	<key>CFBundleExecutable</key><string>openbts-ui</string>
	<key>CFBundlePackageType</key><string>APPL</string>
	<key>CFBundleVersion</key><string>1</string>
	<key>LSUIElement</key><true/>
</dict></plist>
PLIST
cat > "$APP/Contents/MacOS/openbts-ui" <<SCRIPT
#!/bin/bash
exec /usr/bin/python3 "$PREFIX/ui/openbts_ui.py" --launch
SCRIPT
chmod +x "$APP/Contents/MacOS/openbts-ui"

echo "Installed into $PREFIX. Open $APP to start."
