#!/bin/bash
#
# Provision one subscriber (SIM) in the OpenBTS subscriber registry.
#
#   package/macos/add-subscriber.sh IMSI MSISDN [KI]
#   package/macos/add-subscriber.sh --list
#   package/macos/add-subscriber.sh --remove IMSI
#
# IMSI    15 digits; must start with the cell's MCC+MNC (default 00101 = test network).
# MSISDN  the number the phone is reachable on (digits only), e.g. 2001.
# KI      optional 32 hex digits; give it only if the SIM's Ki is known and you want
#         authentication. Without it the cell does not authenticate the SIM.
#
# The registry is the SQLite file the sipauthserve daemon reads (SubscriberRegistry.db):
#   SUBSCRIBER_DB=/path/to/sqlite3.db   or   PREFIX=/opt/openbts (default)
# Writing /opt/openbts needs the same rights as the daemon's user (usually root).

set -euo pipefail

PREFIX=${PREFIX:-/opt/openbts}
DB=${SUBSCRIBER_DB:-$PREFIX/var/lib/OpenBTS/sqlite3.db}

[ -f "$DB" ] || { echo "no subscriber database at $DB (run setup-db.sh first, or set SUBSCRIBER_DB)" >&2; exit 1; }

case "${1:-}" in
	--list)
		sqlite3 -header -column "$DB" "select s.name, s.username as imsi, s.callerid as msisdn, \
			case when s.ki<>'' then 'yes' else 'no' end as ki, d.exten from sip_buddies s \
			left join dialdata_table d on d.dial = s.username order by s.id"
		exit 0 ;;
	--remove)
		imsi=${2:-}
		[[ $imsi =~ ^[0-9]{14,15}$ ]] || { echo "usage: $0 --remove IMSI" >&2; exit 2; }
		sqlite3 "$DB" "delete from sip_buddies where username in ('IMSI$imsi','$imsi'); delete from dialdata_table where dial in ('IMSI$imsi','$imsi');"
		echo "removed $imsi"; exit 0 ;;
esac

imsi=${1:-}; msisdn=${2:-}; ki=${3:-}
[[ $imsi =~ ^[0-9]{14,15}$ ]]   || { echo "IMSI must be 14-15 digits" >&2; exit 2; }
[[ $msisdn =~ ^[0-9]{3,15}$ ]]  || { echo "MSISDN must be 3-15 digits" >&2; exit 2; }
[[ -z $ki || $ki =~ ^[0-9A-Fa-f]{32}$ ]] || { echo "KI must be 32 hex digits" >&2; exit 2; }

# sipauthserve and smqueue look subscribers up as "IMSI<digits>"; without the prefix
# the phone is rejected as unknown. Inputs are validated above, so interpolating
# them is safe. The bare form is deleted too: earlier versions of this script wrote it.
sqlite3 "$DB" <<SQL
begin;
delete from sip_buddies where username in ('IMSI$imsi','$imsi');
delete from dialdata_table where dial in ('IMSI$imsi','$imsi');
insert into sip_buddies (username, name, callerid, ki, host, allow, ipaddr)
	values ('IMSI$imsi', 'IMSI$imsi', '$msisdn', '$ki', 'dynamic', 'gsm', '127.0.0.1');
insert into dialdata_table (dial, exten) values ('IMSI$imsi', '$msisdn');
commit;
SQL
echo "provisioned IMSI $imsi as number $msisdn$([ -n "$ki" ] && echo ' (with Ki)')"
