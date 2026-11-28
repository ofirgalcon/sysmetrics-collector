#!/bin/bash
# Build a component pkg for the sysmetrics collector (Apple Silicon LaunchDaemon).

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PKG_DIR="$(cd "$(dirname "$0")" && pwd)"
VERSION="$(/usr/bin/awk -F"'" '/^SCRIPT_VERSION = / { print $2; exit }' "${ROOT}/scripts/sysmetrics_collect.py")"
IDENTIFIER="com.github.munkireport.sysmetrics"
STAGE="${PKG_DIR}/build/root"
SCRIPTS_STAGE="${PKG_DIR}/build/scripts"
OUT_DIR="${PKG_DIR}/build"
PKG="${OUT_DIR}/sysmetrics-${VERSION}.pkg"

if [[ -z "${VERSION}" ]]; then
    echo "Could not read SCRIPT_VERSION from sysmetrics_collect.py" >&2
    exit 1
fi

rm -rf "${PKG_DIR}/build"
mkdir -p \
    "${STAGE}/usr/local/munkireport/sysmetrics" \
    "${STAGE}/Library/LaunchDaemons" \
    "${STAGE}/etc/newsyslog.d" \
    "${SCRIPTS_STAGE}"

install -m 0755 "${ROOT}/scripts/sysmetrics_collect.py" \
    "${STAGE}/usr/local/munkireport/sysmetrics/sysmetrics_collect.py"
install -m 0644 "${ROOT}/launchd/com.github.munkireport.sysmetrics.plist" \
    "${STAGE}/Library/LaunchDaemons/com.github.munkireport.sysmetrics.plist"
install -m 0644 "${ROOT}/launchd/sysmetrics.newsyslog.conf" \
    "${STAGE}/etc/newsyslog.d/com.github.munkireport.sysmetrics.conf"
install -m 0755 "${PKG_DIR}/scripts/preinstall" "${SCRIPTS_STAGE}/preinstall"
install -m 0755 "${PKG_DIR}/scripts/postinstall" "${SCRIPTS_STAGE}/postinstall"

pkgbuild \
    --root "${STAGE}" \
    --scripts "${SCRIPTS_STAGE}" \
    --identifier "${IDENTIFIER}" \
    --version "${VERSION}" \
    --ownership recommended \
    --install-location / \
    "${PKG}"

# Sign with Developer ID Installer when present.
# SIGN_IDENTITY overrides auto-detect; SIGN_IDENTITY=none skips signing.
IDENTITY="${SIGN_IDENTITY:-}"
if [[ -z "${IDENTITY}" ]]; then
    IDENTITY="$(security find-identity -v -p basic 2>/dev/null \
        | /usr/bin/awk -F'"' '/Developer ID Installer:/ { print $2; exit }')"
fi

if [[ -n "${IDENTITY}" && "${IDENTITY}" != "none" ]]; then
    SIGNED="${PKG}.signed"
    if productsign --sign "${IDENTITY}" "${PKG}" "${SIGNED}" 2>/dev/null; then
        mv "${SIGNED}" "${PKG}"
        echo "Signed: ${IDENTITY} (with timestamp)"
    elif productsign --timestamp=none --sign "${IDENTITY}" "${PKG}" "${SIGNED}"; then
        mv "${SIGNED}" "${PKG}"
        echo "Signed: ${IDENTITY} (no timestamp — Apple TSA unreachable)"
    else
        rm -f "${SIGNED}"
        echo "Signing failed; leaving unsigned pkg" >&2
        exit 1
    fi
    pkgutil --check-signature "${PKG}"
else
    echo "No Developer ID Installer identity; leaving unsigned"
fi

echo "Built ${PKG}"
echo "Identifier: ${IDENTIFIER}"
echo "Version: ${VERSION}"
ls -lh "${PKG}"
