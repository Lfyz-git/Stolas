#!/bin/sh
set -eu
arch="$(apk --print-arch)"
case "$arch" in x86_64|aarch64) ;; *) echo 'Unsupported APK architecture' >&2; exit 1 ;; esac
mkdir /tmp/stolas-apks
# Generated TSVs are derived from the reviewed JSON lock, no live index is used.
while IFS=' ' read -r checksum url; do
    name="${url##*/}"
    if [ -f /tmp/apk-bundle/BUNDLED ]; then
        if ! cp "/tmp/apk-bundle/$arch/$name" "/tmp/stolas-apks/$name"; then
            printf 'STOLAS_APK_ERROR missing %s %s\n' "$arch" "$name" >&2
            exit 1
        fi
    else
        printf 'Downloading locked APK: %s\n' "$url"
        if ! wget -q -O "/tmp/stolas-apks/$name" "$url"; then
            printf 'STOLAS_APK_ERROR download %s %s\n' "$arch" "$name" >&2
            printf 'Locked APK unavailable: %s\nUse a release archive with bundled APKs.\n' "$url" >&2
            exit 1
        fi
    fi
    if ! printf '%s  %s\n' "$checksum" "/tmp/stolas-apks/$name" | sha256sum -c -; then
        printf 'STOLAS_APK_ERROR checksum %s %s\n' "$arch" "$name" >&2
        exit 1
    fi
done < "/tmp/apk-$arch.lock"
if ! apk add --no-network /tmp/stolas-apks/*.apk; then
    printf 'STOLAS_APK_ERROR install %s packages\n' "$arch" >&2
    exit 1
fi
rm -rf /tmp/stolas-apks /tmp/apk-bundle
rm /tmp/apk-*.lock
