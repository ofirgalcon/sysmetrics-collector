#!/bin/bash
# Re-sign the built sysmetrics pkg with an Apple timestamp, notarize, and staple.
# Run this in Terminal.app so Apple TSA / notary hosts are reachable.
#
# Required env (or a keychain profile):
#   NOTARY_KEYCHAIN_PROFILE   preferred — xcrun notarytool store-credentials …
# Or legacy altool-style:
#   NOTARY_APPLE_ID  NOTARY_TEAM_ID  (+ app-specific password in keychain service "altool")
# Optional:
#   SIGN_IDENTITY   Developer ID Installer identity (required if pkg needs TSA re-sign)

set -euo pipefail

export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin"
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
unset GIT_HTTP_PROXY GIT_HTTPS_PROXY SOCKS_PROXY SOCKS5_PROXY socks_proxy socks5_proxy

PKG_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "${PKG_DIR}/.." && pwd)"
VERSION="$(/usr/bin/awk -F"'" '/^SCRIPT_VERSION = / { print $2; exit }' "${ROOT}/scripts/sysmetrics_collect.py")"
PKG="${PKG_DIR}/build/sysmetrics-${VERSION}.pkg"
SIGNED="${PKG_DIR}/build/sysmetrics-${VERSION}-ts.pkg"
IDENTITY="${SIGN_IDENTITY:-}"
APPLE_ID="${NOTARY_APPLE_ID:-}"
TEAM_ID="${NOTARY_TEAM_ID:-}"
PROFILE="${NOTARY_KEYCHAIN_PROFILE:-}"

if [[ ! -f "${PKG}" ]]; then
    echo "Missing ${PKG}; run ./package/build.sh first." >&2
    exit 1
fi

# build.sh often already stamped the pkg. Skip TSA re-sign when present.
if pkgutil --check-signature "${PKG}" 2>/dev/null | grep -q 'Signed with a trusted timestamp'; then
    echo "Pkg already has a trusted timestamp; skipping TSA re-sign."
    pkgutil --check-signature "${PKG}"
else
    if [[ -z "${IDENTITY}" ]]; then
        echo "Pkg has no trusted timestamp and SIGN_IDENTITY is unset." >&2
        echo "Set SIGN_IDENTITY='Developer ID Installer: Your Name (TEAMID)' or re-run build.sh on a network that can reach timestamp.apple.com." >&2
        exit 1
    fi
    echo "Timestamp probe..."
    if ! curl -sS -m 20 -o /dev/null -w "tsa_http=%{http_code}\n" https://timestamp.apple.com/; then
        echo "TSA unreachable and pkg has no trusted timestamp." >&2
        echo "Re-run ./package/build.sh when timestamp.apple.com:443 works, or sign on another network." >&2
        exit 1
    fi
    echo "Re-signing ${PKG} with Apple timestamp..."
    productsign --sign "${IDENTITY}" "${PKG}" "${SIGNED}"
    mv "${SIGNED}" "${PKG}"
    pkgutil --check-signature "${PKG}"
fi

echo "Submitting to Apple notary service..."
if [[ -n "${PROFILE}" ]]; then
    xcrun notarytool submit "${PKG}" --keychain-profile "${PROFILE}" --wait --progress
elif [[ -n "${APPLE_ID}" && -n "${TEAM_ID}" ]]; then
    PASS="$(security find-generic-password -s "altool" -a "${APPLE_ID}" -w 2>/dev/null || true)"
    if [[ -z "${PASS}" ]]; then
        echo "No altool password for ${APPLE_ID}." >&2
        echo "Prefer: xcrun notarytool store-credentials  then set NOTARY_KEYCHAIN_PROFILE=…" >&2
        exit 1
    fi
    xcrun notarytool submit "${PKG}" \
        --apple-id "${APPLE_ID}" \
        --team-id "${TEAM_ID}" \
        --password "${PASS}" \
        --wait \
        --progress
else
    echo "Set NOTARY_KEYCHAIN_PROFILE (recommended) or NOTARY_APPLE_ID + NOTARY_TEAM_ID." >&2
    exit 1
fi

echo "Stapling..."
xcrun stapler staple "${PKG}"
xcrun stapler validate "${PKG}"
spctl --assess --type install -vv "${PKG}" 2>&1 || true
ls -lh "${PKG}"
echo "Notarized: ${PKG}"
