#!/bin/bash
# Install the Apple Silicon sysmetrics collector and LaunchDaemon.

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    echo "Run with sudo." >&2
    exit 1
fi

ROOT="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_DIR="/usr/local/munkireport/sysmetrics"
DATA_DIR="/Library/MunkiReport/sysmetrics"
SCRIPT_DST="${SCRIPT_DIR}/sysmetrics_collect.py"
PLIST_DST="/Library/LaunchDaemons/com.github.munkireport.sysmetrics.plist"
NEWSYSLOG_DST="/etc/newsyslog.d/com.github.munkireport.sysmetrics.conf"
LABEL="com.github.munkireport.sysmetrics"
OLD_PLIST="/Library/LaunchDaemons/com.krystal.sysmetrics.plist"
PY="/usr/local/munkireport/munkireport-python3"

if [[ ! -x "${PY}" ]]; then
    PY="/usr/bin/python3"
fi

install -d -m 0755 -o root -g wheel "${SCRIPT_DIR}" "${DATA_DIR}"
install -m 0755 -o root -g wheel "${ROOT}/scripts/sysmetrics_collect.py" "${SCRIPT_DST}"
install -m 0644 -o root -g wheel "${ROOT}/launchd/com.github.munkireport.sysmetrics.plist" "${PLIST_DST}"
install -m 0644 -o root -g wheel "${ROOT}/launchd/sysmetrics.newsyslog.conf" "${NEWSYSLOG_DST}"

if [[ "${PY}" != "/usr/local/munkireport/munkireport-python3" ]]; then
    /usr/libexec/PlistBuddy -c "Set :ProgramArguments:0 ${PY}" "${PLIST_DST}"
fi

launchctl bootout "system/com.krystal.sysmetrics" 2>/dev/null || true
rm -f "${OLD_PLIST}"
rm -rf /usr/local/sysmetrics

launchctl bootout "system/${LABEL}" 2>/dev/null || true
launchctl bootstrap system "${PLIST_DST}"
launchctl enable "system/${LABEL}"
launchctl kickstart -k "system/${LABEL}"

echo "Installed ${LABEL}"
echo "Script: ${SCRIPT_DST}"
echo "Database: ${DATA_DIR}/sysmetrics.sqlite"
echo "Log: /var/log/sysmetrics.log"
echo "Interpreter: ${PY}"
