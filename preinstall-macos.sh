#!/bin/bash

##########################################################
# macOS pre-installation script for OpenBTS.             #
# Mirrors preinstall.sh (the Ubuntu/apt script) using    #
# Homebrew instead. Builds OpenBTS and the daemons it    #
# needs for voice and SMS: subscriberRegistry            #
# (sipauthserve) and smqueue, plus liba53 (A5/3).        #
#                                                        #
# Everything installs under /opt/openbts (override with  #
# PREFIX=...); see PORTING.md for the layout and what    #
# does and does not work on macOS.                       #
##########################################################

set -euo pipefail

if [ "$(uname)" != "Darwin" ]; then
	echo "This script is for macOS only; use preinstall.sh on Linux." >&2
	exit 1
fi

if ! command -v brew >/dev/null 2>&1; then
	echo "Homebrew not found. Install it from https://brew.sh first." >&2
	exit 1
fi
BREW_PREFIX=$(brew --prefix)

PREFIX=${PREFIX:-/opt/openbts}
# liba53, subscriberRegistry and smqueue each have a macOS branch in these repositories.
DEPS_URL=${OPENBTS_DEPS_URL:-https://github.com/marcojm0690}
DEPS_BRANCH=${OPENBTS_DEPS_BRANCH:-macos}
JOBS=$(sysctl -n hw.ncpu)

TOP=$(cd "$(dirname "$0")" && pwd)
cd "$TOP"

# Installing compilation dependencies.
# - cppzmq: provides zmq.hpp (NodeManager); plain zeromq only ships zmq.h.
# - libosip, ortp: SIP/RTP stack.
# - make: Apple's /usr/bin/make is GNU Make 3.81 (2006) and interleaves parallel
#   output unreadably; gmake (4.x) is used below.
brew install autoconf automake libtool pkgconf libosip ortp cppzmq zeromq \
	libusb sqlite readline openssl@3 cmake wget uhd make

# Cloning submodules (CommonLibs and NodeManager, macOS branches).
git submodule sync
git submodule update --init

# A place to install to. Created once with sudo and handed to the current user so the
# builds and `gmake install` of the daemons below need no privileges.
if [ ! -d "$PREFIX" ] || [ ! -w "$PREFIX" ]; then
	sudo mkdir -p "$PREFIX"
	sudo chown "$(id -un)" "$PREFIX"
fi

# Dependencies that are separate repositories are cloned here (git-ignored).
mkdir -p deps
fetch() {	# name
	if [ ! -d "deps/$1/.git" ]; then
		git clone --branch "$DEPS_BRANCH" "$DEPS_URL/$1.git" "deps/$1"
	fi
	(cd "deps/$1" && git submodule update --init)
}

# Installing liba53 (A5/3). Its Makefile builds a .dylib on macOS and installs into the
# Homebrew prefix.
fetch liba53
(cd deps/liba53 && make && make PREFIX="$BREW_PREFIX" install)

# Installing subscriberRegistry (sipauthserve) and smqueue.
for pkg in subscriberRegistry smqueue; do
	fetch $pkg
	(cd "deps/$pkg" && autoreconf -i && MAKE=gmake ./configure --prefix="$PREFIX" \
		&& gmake -j"$JOBS" && gmake install)
done

# Installing OpenBTS itself. `make install` is separate (it writes the launchd plists
# into /Library/LaunchDaemons, which needs root).
autoreconf -i
MAKE=gmake ./configure --with-uhd --prefix="$PREFIX"
gmake -j"$JOBS"

cat <<MSG

Done. OpenBTS, sipauthserve, smqueue and liba53 are built.

Next:
  sudo gmake install                      # OpenBTS, transceiver, launchd plists
  package/macos/setup-db.sh               # config databases under $PREFIX/etc/OpenBTS

Run (each in its own terminal, or use the launchd plists):
  $PREFIX/sbin/sipauthserve
  $PREFIX/sbin/smqueue
  cd $PREFIX/OpenBTS && sudo ./OpenBTS    # needs a UHD-supported SDR (or OPENBTS_FILESINK=<prefix> for none)

See PORTING.md for what is and isn't working yet on macOS.
MSG
