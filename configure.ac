dnl
dnl Copyright 2008, 2009, 2010 Free Software Foundation, Inc.
dnl Copyright 2014 Range Networks, Inc.
dnl
dnl This software is distributed under the terms of the GNU Public License.
dnl See the COPYING file in the main directory for details.
dnl
dnl This program is free software: you can redistribute it and/or modify
dnl it under the terms of the GNU General Public License as published by
dnl the Free Software Foundation, either version 3 of the License, or
dnl (at your option) any later version.
dnl
dnl This program is distributed in the hope that it will be useful,
dnl but WITHOUT ANY WARRANTY; without even the implied warranty of
dnl MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
dnl GNU General Public License for more details.
dnl
dnl You should have received a copy of the GNU General Public License
dnl along with this program.  If not, see <http://www.gnu.org/licenses/>.
dnl

AC_PREREQ([2.57])
# must be AC_INIT([openbts], [5.0-master])
AC_INIT(openbts,5.1-master) 

AC_CANONICAL_BUILD
AC_CANONICAL_HOST
AC_CANONICAL_TARGET

AC_CONFIG_AUX_DIR([.])
AM_INIT_AUTOMAKE([-Wno-portability])
AC_CONFIG_HEADERS([config.h])
AC_CONFIG_MACRO_DIR([config])
AC_CONFIG_SRCDIR([apps/OpenBTS.cpp]) # was AC_CONFIG_SRCDIR([config/Makefile.am])

dnl libcoredumper walks /proc/self/maps and only exists on Linux.
case "$host_os" in
  linux*) COREDUMPER_LIBS="-lcoredumper" ;;
  *)      COREDUMPER_LIBS="" ;;
esac
AC_SUBST([COREDUMPER_LIBS])

dnl Install layout. On Linux the historical absolute FHS locations are kept
dnl (/OpenBTS, /etc/OpenBTS, /var/run, ...). On macOS none of them is a good
dnl default: / is read-only (SIP) and /etc/init, rsyslog and logrotate do not
dnl exist, so everything lives under the prefix, which defaults to /opt/openbts.
dnl Each directory can be overridden; they reach the C++ sources as
dnl -DOPENBTS_*_DIR (see CommonLibs/OpenBTSPaths.h and Makefile.common).
openbts_darwin=no
case "$host_os" in
  darwin*) openbts_darwin=yes; ac_default_prefix=/opt/openbts ;;
esac
AM_CONDITIONAL([DARWIN], [test "x$openbts_darwin" = "xyes"])

AC_ARG_WITH([openbts-root],
    [AS_HELP_STRING([--with-openbts-root=DIR], [where the OpenBTS binaries are installed (default: /OpenBTS, macOS: PREFIX/OpenBTS)])],
    [OPENBTS_ROOT_DIR="$withval"], [OPENBTS_ROOT_DIR=""])
AC_ARG_WITH([config-dir],
    [AS_HELP_STRING([--with-config-dir=DIR], [where the configuration databases live (default: /etc/OpenBTS, macOS: PREFIX/etc/OpenBTS)])],
    [OPENBTS_CONFIG_DIR="$withval"], [OPENBTS_CONFIG_DIR=""])
AC_ARG_WITH([run-dir],
    [AS_HELP_STRING([--with-run-dir=DIR], [where the real-time reporting databases live (default: /var/run, macOS: PREFIX/var/run/openbts)])],
    [OPENBTS_RUN_DIR="$withval"], [OPENBTS_RUN_DIR=""])
AC_ARG_WITH([log-dir],
    [AS_HELP_STRING([--with-log-dir=DIR], [where the statistics database and logs live (default: /var/log, macOS: PREFIX/var/log)])],
    [OPENBTS_LOG_DIR="$withval"], [OPENBTS_LOG_DIR=""])
AC_ARG_WITH([subscriber-db],
    [AS_HELP_STRING([--with-subscriber-db=FILE], [subscriber registry database (default: /var/lib/asterisk/sqlite3dir/sqlite3.db, macOS: PREFIX/var/lib/OpenBTS/sqlite3.db)])],
    [OPENBTS_SUBSCRIBER_DB="$withval"], [OPENBTS_SUBSCRIBER_DB=""])
AC_ARG_WITH([lib-dir],
    [AS_HELP_STRING([--with-lib-dir=DIR], [where persistent state such as the smqueue CDR lives (default: /var/lib/OpenBTS, macOS: PREFIX/var/lib/OpenBTS)])],
    [OPENBTS_LIB_DIR="$withval"], [OPENBTS_LIB_DIR=""])

case "$host_os" in
  darwin*)
    if test "x$prefix" = "xNONE"; then openbts_pfx="$ac_default_prefix"; else openbts_pfx="$prefix"; fi
    : ${OPENBTS_ROOT_DIR:="$openbts_pfx/OpenBTS"}
    : ${OPENBTS_CONFIG_DIR:="$openbts_pfx/etc/OpenBTS"}
    : ${OPENBTS_RUN_DIR:="$openbts_pfx/var/run/openbts"}
    : ${OPENBTS_LOG_DIR:="$openbts_pfx/var/log"}
    : ${OPENBTS_LIB_DIR:="$openbts_pfx/var/lib/OpenBTS"}
    : ${OPENBTS_SUBSCRIBER_DB:="$OPENBTS_LIB_DIR/sqlite3.db"}
    ;;
  *)
    : ${OPENBTS_ROOT_DIR:=/OpenBTS}
    : ${OPENBTS_CONFIG_DIR:=/etc/OpenBTS}
    : ${OPENBTS_RUN_DIR:=/var/run}
    : ${OPENBTS_LOG_DIR:=/var/log}
    : ${OPENBTS_LIB_DIR:=/var/lib/OpenBTS}
    : ${OPENBTS_SUBSCRIBER_DB:=/var/lib/asterisk/sqlite3dir/sqlite3.db}
    ;;
esac
AC_SUBST([OPENBTS_ROOT_DIR])
AC_SUBST([OPENBTS_CONFIG_DIR])
AC_SUBST([OPENBTS_RUN_DIR])
AC_SUBST([OPENBTS_LOG_DIR])
AC_SUBST([OPENBTS_LIB_DIR])
AC_SUBST([OPENBTS_SUBSCRIBER_DB])

dnl Checks for programs.
: ${CXXFLAGS=""} ## remove auto setting of CXXFLAGS = -g -O2
AC_PROG_CXX 
AC_PROG_AWK
AC_PROG_CC
AC_PROG_INSTALL
AC_PROG_LN_S
AC_PROG_MAKE_SET
AM_PROG_AS ## GNU radio
AC_PATH_PROG([RM_PROG], [rm])  ## GNU radio
# (oley) uncomment if any libraries are being generated
# AC_PROG_RANLIB	

# AC_LIBTOOL_WIN32_DLL
# AC_PROG_LIBTOOL
LT_INIT

AC_ENABLE_SHARED	dnl do build shared libraries
AC_DISABLE_STATIC	dnl don't build static libraries

dnl Checks for header files.
AC_HEADER_STDC
dnl This is required for GnuRadio includes to understand endianess correctly:
AC_CHECK_HEADERS([byteswap.h])
# AC_CHECK_HEADERS([arpa/inet.h fcntl.h inttypes.h limits.h malloc.h netdb.h netinet/in.h stddef.h stdint.h stdlib.h string.h sys/file.h sys/ioctl.h sys/mount.h sys/param.h sys/socket.h sys/time.h syslog.h unistd.h utime.h])

dnl Checks for typedefs, structures, and compiler characteristics.
AC_C_CONST
AC_C_INLINE
AC_TYPE_SIZE_T
AC_HEADER_TIME
AC_C_BIGENDIAN

AC_ARG_WITH(usrp1, [
    AS_HELP_STRING([--with-usrp1],
        [enable USRP1 gnuradio based transceiver])
])

AC_ARG_WITH(uhd, [
    AS_HELP_STRING([--with-uhd],
        [enable UHD based transceiver])
])

AC_ARG_WITH(singledb, [
    AS_HELP_STRING([--with-singledb],
        [enable single daughterboard use on USRP1])
])

AS_IF([test "x$with_usrp1" = "xyes"], [
    PKG_CHECK_MODULES(USRP, usrp >= 3.3)
    # Find and define supported SIMD extensions
    AX_EXT
])

AS_IF([test "x$with_uhd" = "xyes"],[
    PKG_CHECK_MODULES(UHD, uhd >= 003.009,
        [AC_DEFINE(USE_UHD_3_9, 1, UHD version 3.9.0 or higher)],
        [PKG_CHECK_MODULES(UHD, uhd >= 003.005.004)]
    )
    AC_DEFINE(USE_UHD, 1, Other UHD versions)
    AX_EXT
])

AS_IF([test "x$with_singledb" = "xyes"], [
    AC_DEFINE(SINGLEDB, 1, Define to 1 for single daughterboard)
])

AM_CONDITIONAL(UHD, [test "x$with_uhd" = "xyes"])
AM_CONDITIONAL(USRP1, [test "x$with_usrp1" = "xyes"])

dnl On macOS (and other non-FHS systems), dependencies installed via Homebrew
dnl or MacPorts don't live under /usr/include or /usr/local/include, so the
dnl historical hardcoded path checks below never find them. Probe for common
dnl package-manager prefixes and add them to CPPFLAGS/LDFLAGS before doing
dnl any header/library checks. This is additive and a no-op on a stock
dnl Ubuntu/Debian system where /usr/include already has everything.
case "$host_os" in
  darwin*)
    for BREWCMD in brew /opt/homebrew/bin/brew /usr/local/bin/brew; do
      if $BREWCMD --prefix >/dev/null 2>&1; then
        BREW_PREFIX=`$BREWCMD --prefix`
        break
      fi
    done
    if test -n "$BREW_PREFIX"; then
      CPPFLAGS="$CPPFLAGS -I$BREW_PREFIX/include"
      LDFLAGS="$LDFLAGS -L$BREW_PREFIX/lib"
      dnl Keg-only formulae are not symlinked into the prefix; add each one
      dnl explicitly when present.
      for pkg in zeromq cppzmq ortp libosip openssl@3 readline sqlite; do
        pkgdir=`$BREWCMD --prefix "$pkg" 2>/dev/null`
        if test -n "$pkgdir" -a -d "$pkgdir/include"; then
          CPPFLAGS="$CPPFLAGS -I$pkgdir/include"
          LDFLAGS="$LDFLAGS -L$pkgdir/lib"
        fi
      done
    fi
    if test -d /opt/local/include; then
      dnl MacPorts
      CPPFLAGS="$CPPFLAGS -I/opt/local/include"
      LDFLAGS="$LDFLAGS -L/opt/local/lib"
    fi
    ;;
esac

dnl Check for libzmq
AC_CHECK_HEADER([zmq.h], ,
    [AC_MSG_ERROR([zmq.h not found. On Ubuntu, install the libzmq3-dev package; on macOS, run $ brew install zeromq])])
dnl zmq.hpp is a C++ header (it pulls in <cassert>, <vector>, etc.), so it
dnl must be checked with the C++ compiler, not the default C one, or the
dnl check spuriously fails.
AC_LANG_PUSH([C++])
AC_CHECK_HEADER([zmq.hpp], ,
    [AC_MSG_ERROR([zmq.hpp not found. On Ubuntu, install the libzmq3-dev package (or cppzmq-dev on 24.04+); on macOS, run $ brew install cppzmq])])
AC_LANG_POP([C++])
AC_CHECK_LIB(zmq, zmq_init, ,[AC_MSG_ERROR([Cannot link with -lzmq. On Ubuntu, install the libzmq3-dev package; on macOS, run $ brew install zeromq])])
AC_MSG_CHECKING([whether libzmq installation works])
AC_LINK_IFELSE([AC_LANG_PROGRAM([#include <zmq.h>],
                                [zmq_init(1);])],
               [AC_MSG_RESULT([yes])],
               [AC_MSG_ERROR([no. On Ubuntu, install the libzmq3-dev package; on macOS, run $ brew install zeromq])])

dnl Check for liba53
AC_CHECK_HEADER([a53.h], ,
    [AC_MSG_ERROR([a53.h not found. Install the liba53 package or manually build and install with $ sudo ./tools/install_liba53.sh])])
dnl NOTE: the historical check here probed for the symbol "_init", which is
dnl not a real liba53 API -- it merely happens to always be present in an
dnl ELF .so (from crtbegin/crtend) whether or not the library actually
dnl links. That made this check vacuous on Linux and a hard failure
dnl everywhere else (e.g. Mach-O dylibs on macOS have no such symbol).
dnl a53.h doesn't wrap its declaration in extern "C", so A53_GSM is
dnl C++-mangled in the library (which is fine -- a53.h's only consumer in
dnl this tree, GSML1FEC.h, is C++ too). AC_CHECK_LIB's own C++ support
dnl always declares the probed symbol as extern "C", so it can never find
dnl a genuinely-mangled symbol like this one -- link against the real
dnl header instead, exactly as it's really used.
AC_LANG_PUSH([C++])
AC_MSG_CHECKING([for A53_GSM in -la53])
saved_LIBS="$LIBS"
LIBS="-la53 $LIBS"
AC_LINK_IFELSE([AC_LANG_PROGRAM([#include <a53.h>],
                                [u8 k=0,b1=0,b2=0; A53_GSM(&k,1,0,&b1,&b2);])],
               [AC_MSG_RESULT([yes])],
               [LIBS="$saved_LIBS"
                AC_MSG_RESULT([no])
                AC_MSG_ERROR([Cannot link with -la53. Install the liba53 package or manually build and install with $ sudo ./tools/install_liba53.sh])])
AC_LANG_POP([C++])

dnl Check for sip+rtp libs
dnl On this system, Homebrew's ortp formula builds only an
dnl ortp.framework/bctoolbox.framework bundle (no conventional
dnl libortp.dylib/.a alongside it, despite what its own .pc file claims) --
dnl a "-lortp" link will fail to find anything even though ortp is
dnl installed. Detect that case and link against the frameworks instead.
AC_MSG_CHECKING([how to link liboRTP])
ORTP_LIBS="-lortp"
saved_LIBS="$LIBS"
LIBS="$ORTP_LIBS $LIBS"
AC_LINK_IFELSE([AC_LANG_PROGRAM([#include <ortp/ortp.h>],[ortp_init();])],
    [AC_MSG_RESULT([$ORTP_LIBS])],
    [ortp_fw_dir=""
     if test -n "$BREW_PREFIX"; then
       ortp_pkgdir=`$BREWCMD --prefix ortp 2>/dev/null`
       if test -n "$ortp_pkgdir" -a -d "$ortp_pkgdir/Frameworks/ortp.framework"; then
         ortp_fw_dir="$ortp_pkgdir/Frameworks"
       fi
     fi
     if test -n "$ortp_fw_dir"; then
       ORTP_LIBS="-F$ortp_fw_dir -framework ortp -framework bctoolbox -Wl,-rpath,$ortp_fw_dir"
       LIBS="$ORTP_LIBS $saved_LIBS"
       AC_LINK_IFELSE([AC_LANG_PROGRAM([#include <ortp/ortp.h>],[ortp_init();])],
           [AC_MSG_RESULT([$ORTP_LIBS])],
           [LIBS="$saved_LIBS"
            AC_MSG_RESULT([no])
            AC_MSG_ERROR([Cannot link against oRTP (tried -lortp and the ortp.framework bundle). On Ubuntu, install the libortp-dev package; on macOS, run $ brew install ortp])])
     else
       LIBS="$saved_LIBS"
       AC_MSG_RESULT([no])
       AC_MSG_ERROR([Cannot link against oRTP. On Ubuntu, install the libortp-dev package; on macOS, run $ brew install ortp])
     fi])
LIBS="$saved_LIBS"
AC_SUBST([ORTP_LIBS])

AC_MSG_CHECKING([ortp api version])
AS_IF([$CXX $CPPFLAGS $LDFLAGS -o config/test_ortp_version config/test_ortp_version.cpp $ORTP_LIBS >/dev/null 2>&1], [
	AC_DEFINE(ORTP_NEW_API, 1, rtp_session_set_local_addr takes four arguments)
	AC_MSG_RESULT([>= 0.22.0])
	],
	[AC_MSG_RESULT([< 0.22.0])])

dnl Check for other misc libs
# AC_CHECK_LIB([sqlite3], [main])

dnl Check for glibc-specific network functions
AC_CHECK_FUNC(gethostbyname_r, [AC_DEFINE(HAVE_GETHOSTBYNAME_R, 1, [Define if libc implements gethostbyname_r])])
AC_CHECK_FUNC(gethostbyname2_r, [AC_DEFINE(HAVE_GETHOSTBYNAME2_R, 1, [Define if libc implements gethostbyname2_r])])

dnl Output files
AC_CONFIG_FILES([\
    Makefile \
    apps/Makefile \
    config/Makefile \
    doc/Makefile \
    CommonLibs/Makefile \
    Globals/Makefile \
    Control/Makefile \
    GSMShare/Makefile \
    GSM/Makefile \
    GPRS/Makefile \
    SGSNGGSN/Makefile \
    SIP/Makefile \
    SMS/Makefile \
    TransceiverRAD1/Makefile \
    Transceiver52M/Makefile \
    TRXManager/Makefile \
    CLI/Makefile \
    Peering/Makefile \
    NodeManager/Makefile \
    Scanning/Makefile \
])
AC_OUTPUT
