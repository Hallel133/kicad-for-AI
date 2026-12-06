#!/usr/bin/env bash
# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.
#
# Sign KiCad.app with a Developer ID certificate, notarize it with Apple and staple the ticket.
#
# Usage: sign-and-notarize.sh <path/to/KiCad.app>
#
# Reads these environment variables (GitHub repository secrets in CI):
#   MACOS_CERTIFICATE_P12_BASE64  Developer ID Application certificate and key, .p12, base64-encoded
#   MACOS_CERTIFICATE_PASSWORD    password of the .p12
#   MACOS_SIGNING_IDENTITY        e.g. "Developer ID Application: Jane Doe (AB12CD34EF)"
#   APPLE_ID                      Apple ID e-mail used for notarization
#   APPLE_APP_SPECIFIC_PASSWORD   app-specific password of that Apple ID
#   APPLE_TEAM_ID                 10-character team ID

set -euo pipefail

app=${1:?usage: sign-and-notarize.sh <path/to/KiCad.app>}
here=$( cd "$( dirname "$0" )" && pwd )
entitlements="$here/kicad.entitlements"

for var in MACOS_CERTIFICATE_P12_BASE64 MACOS_CERTIFICATE_PASSWORD MACOS_SIGNING_IDENTITY \
           APPLE_ID APPLE_APP_SPECIFIC_PASSWORD APPLE_TEAM_ID; do
    if [ -z "${!var:-}" ]; then
        echo "error: $var is not set" >&2
        exit 1
    fi
done

work=$( mktemp -d )
keychain="$work/signing.keychain-db"
keychain_password=$( uuidgen )
original_keychains=$( security list-keychains -d user | tr -d '"' )

cleanup() {
    # shellcheck disable=SC2086
    security list-keychains -d user -s $original_keychains || true
    security delete-keychain "$keychain" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

# ------------------------------------------------------------------ temporary keychain with the certificate
security create-keychain -p "$keychain_password" "$keychain"
security set-keychain-settings -lut 21600 "$keychain"
security unlock-keychain -p "$keychain_password" "$keychain"

printf '%s' "$MACOS_CERTIFICATE_P12_BASE64" | base64 --decode > "$work/certificate.p12"
security import "$work/certificate.p12" -k "$keychain" -P "$MACOS_CERTIFICATE_PASSWORD" -T /usr/bin/codesign
rm -f "$work/certificate.p12"
security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$keychain_password" "$keychain" > /dev/null
# shellcheck disable=SC2086
security list-keychains -d user -s "$keychain" $original_keychains

sign() {
    codesign --force --timestamp --options runtime --entitlements "$entitlements" \
             --keychain "$keychain" --sign "$MACOS_SIGNING_IDENTITY" "$1"
}

# ------------------------------------------------------------------ sign inside out
# Every Mach-O file first, deepest paths first; then nested bundles (find -depth lists children before
# their parents); then the application itself.
echo "Signing Mach-O files"
count=0

while IFS= read -r file; do
    if file -b "$file" | grep -q "Mach-O"; then
        sign "$file"
        count=$(( count + 1 ))
    fi
done < <( find "$app" -type f \( -perm -u+x -o -name '*.dylib' -o -name '*.so' -o -name '*.kiface' \) \
              | awk '{ print gsub( "/", "/" ) "\t" $0 }' | sort -rn | cut -f2- )

echo "Signed $count files"

while IFS= read -r bundle; do
    echo "Signing bundle ${bundle#"$app"/}"
    sign "$bundle"
done < <( find "$app/Contents" -depth -type d \( -name '*.app' -o -name '*.appex' -o -name '*.framework' \) )

sign "$app"
codesign --verify --deep --strict --verbose=2 "$app"

# ------------------------------------------------------------------ notarize and staple
ditto -c -k --keepParent "$app" "$work/notarize.zip"

echo "Submitting for notarization"
xcrun notarytool submit "$work/notarize.zip" \
    --apple-id "$APPLE_ID" --password "$APPLE_APP_SPECIFIC_PASSWORD" --team-id "$APPLE_TEAM_ID" \
    --wait --timeout 2h --output-format json > "$work/notary.json"

status=$( python3 -c 'import json, sys; print( json.load( open( sys.argv[1] ) ).get( "status", "" ) )' "$work/notary.json" )
submission=$( python3 -c 'import json, sys; print( json.load( open( sys.argv[1] ) ).get( "id", "" ) )' "$work/notary.json" )
echo "Notarization $submission: $status"

if [ "$status" != "Accepted" ]; then
    xcrun notarytool log "$submission" \
        --apple-id "$APPLE_ID" --password "$APPLE_APP_SPECIFIC_PASSWORD" --team-id "$APPLE_TEAM_ID" || true
    exit 1
fi

xcrun stapler staple "$app"
xcrun stapler validate "$app"
spctl --assess --type execute --verbose=2 "$app"
