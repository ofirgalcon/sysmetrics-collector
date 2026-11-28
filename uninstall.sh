#!/bin/bash
# Remove the sysmetrics LaunchDaemon, script, database, and log.

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run with sudo." >&2
    exit 1
fi

LABEL="com.github.munkireport.sysmetrics"
PLIST_DST="/Library/LaunchDaemons/com.github.munkireport.sysmetrics.plist"

launchctl bootout "system/${LABEL}" 2>/dev/null || true
launchctl bootout "system/com.krystal.sysmetrics" 2>/dev/null || true
rm -f "${PLIST_DST}"
rm -f /Library/LaunchDaemons/com.krystal.sysmetrics.plist
rm -rf /usr/local/munkireport/sysmetrics
rm -rf /Library/MunkiReport/sysmetrics
rm -rf /usr/local/sysmetrics
rm -f /var/log/sysmetrics.log /var/log/sysmetrics.log.*.bz2
rm -f /etc/newsyslog.d/com.github.munkireport.sysmetrics.conf

echo "Removed ${LABEL}"
