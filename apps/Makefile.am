#
# Copyright 2008 Free Software Foundation, Inc.
# Copyright 2011, 2014 Range Networks, Inc.
#
# This software is distributed under the terms of the GNU Public License.
# See the COPYING file in the main directory for details.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#

include $(top_srcdir)/Makefile.common

DESTDIR := 

# AM_CPPFLAGS = $(STD_DEFINES_AND_INCLUDES)
# AM_CXXFLAGS = -Wall -ldl -pthread

noinst_PROGRAMS = \
	JSONEventsClient \
	OpenBTS \
	OpenBTSCLI
noinst_HEADERS = \
	OpenBTSConfig.h

ourlibs = \
	$(CLI_LA) \
	$(SIP_LA) \
	$(GSM_LA) \
	$(GSMSHARE_LA) \
	$(GPRS_LA) \
	$(SGSNGGSN_LA) \
	$(TRX_LA) \
	$(GLOBALS_LA) \
	$(CONTROL_LA) \
	$(COMMON_LA) \
	$(SMS_LA) \
	$(PEERING_LA) \
	$(NODEMANAGER_LA) \
	$(ORTP_LIBS)

OpenBTS_SOURCES = OpenBTS.cpp GetConfigurationKeys.cpp
OpenBTS_LDADD = $(ourlibs) -ldl $(ORTP_LIBS) -la53 $(COREDUMPER_LIBS)
OpenBTS_LDFLAGS = $(GPROF_OPTIONS) -rdynamic

clilibs= \
	$(GLOBALS_LA)

OpenBTSCLI_SOURCES = OpenBTSCLI.cpp
OpenBTSCLI_LDADD = $(clilibs) -lreadline
OpenBTSCLI_CXXFLAGS = $(AM_CXXFLAGS) -DBUILD_CLI

JSONEventsClient_SOURCES = JSONEventsClient.cpp
JSONEventsClient_LDADD = $(NODEMANAGER_LA)

EXTRA_DIST = \
	CLI \
	OpenBTS.example.sql \
	openbts.conf \
	iptables.rules \
	pf.openbts.conf \
	logrotated.OpenBTS \
	openbtsconfig \
	OpenBTSDo \
	rsyslogd.OpenBTS.conf \
	generateConfigTable.sh \
	exportConfigTable.sh \
	importConfigTable.sh \
	generateTeX.sh

if DARWIN
# macOS: everything lives under the configured directories (default prefix
# /opt/openbts). No Upstart, rsyslog, logrotate or /home/openbts; the services
# are launchd daemons, installed with their paths filled in.
LAUNCHD_DIR = /Library/LaunchDaemons
PLIST_SUBST = sed -e 's|@OPENBTS_ROOT_DIR@|$(OPENBTS_ROOT_DIR)|g' \
	-e 's|@OPENBTS_LOG_DIR@|$(OPENBTS_LOG_DIR)|g' \
	-e 's|@PREFIX@|$(prefix)|g'

install: OpenBTS OpenBTSCLI
	mkdir -p "$(DESTDIR)$(OPENBTS_ROOT_DIR)/" "$(DESTDIR)$(OPENBTS_CONFIG_DIR)/" \
		"$(DESTDIR)$(OPENBTS_RUN_DIR)/" "$(DESTDIR)$(OPENBTS_LOG_DIR)/" \
		"$(DESTDIR)$(OPENBTS_LIB_DIR)/" "$(DESTDIR)$(LAUNCHD_DIR)/"
	install OpenBTS OpenBTSCLI "$(DESTDIR)$(OPENBTS_ROOT_DIR)/"
	sed 's|/OpenBTS/OpenBTSCLI|$(OPENBTS_ROOT_DIR)/OpenBTSCLI|' OpenBTSDo > "$(DESTDIR)$(OPENBTS_ROOT_DIR)/OpenBTSDo"
	chmod +x "$(DESTDIR)$(OPENBTS_ROOT_DIR)/OpenBTSDo"
	install -m 644 OpenBTS.example.sql pf.openbts.conf "$(DESTDIR)$(OPENBTS_CONFIG_DIR)/"
	for p in openbts sipauthserve smqueue; do \
		$(PLIST_SUBST) "$(top_srcdir)/package/macos/org.openbts.$$p.plist.template" \
			> "$(DESTDIR)$(LAUNCHD_DIR)/org.openbts.$$p.plist" || exit 1; \
	done
else
install: OpenBTS OpenBTSCLI
	mkdir -p "$(DESTDIR)$(OPENBTS_ROOT_DIR)/"
	install OpenBTS "$(DESTDIR)$(OPENBTS_ROOT_DIR)/"
	install OpenBTSCLI "$(DESTDIR)$(OPENBTS_ROOT_DIR)/"
	install OpenBTSDo "$(DESTDIR)$(OPENBTS_ROOT_DIR)/"
	chmod +x "$(DESTDIR)$(OPENBTS_ROOT_DIR)/OpenBTSDo"
	install .gdbinit "$(DESTDIR)$(OPENBTS_ROOT_DIR)/"
	mkdir -p "$(DESTDIR)/etc/init/"
	install openbts.conf "$(DESTDIR)/etc/init/"
	mkdir -p "$(DESTDIR)$(OPENBTS_CONFIG_DIR)/"
	install iptables.rules "$(DESTDIR)$(OPENBTS_CONFIG_DIR)/"
	install OpenBTS.example.sql "$(DESTDIR)$(OPENBTS_CONFIG_DIR)/"
	mkdir -p "$(DESTDIR)/etc/rsyslog.d/"
	mkdir -p "$(DESTDIR)/etc/logrotate.d/"
	install rsyslogd.OpenBTS.conf "$(DESTDIR)/etc/rsyslog.d/OpenBTS.conf"
	install logrotated.OpenBTS "$(DESTDIR)/etc/logrotate.d/OpenBTS"
	mkdir -p "$(DESTDIR)/home/openbts/"
	install CLI "$(DESTDIR)/home/openbts/"
	install openbtsconfig "$(DESTDIR)/home/openbts/"
endif
