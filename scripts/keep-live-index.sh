#!/usr/bin/env bash
# Copy the live site's index files into the new site under by-hash. GitHub Pages serves the previous InRelease from its
# cache for some minutes after a publish, and `apt update` fails with it if the files that it names are gone.
# This is best effort and never stops a publish. Only files that a valid InRelease of our own key names are kept.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
skip() { printf '::warning::Live index files not kept: %s\n' "$*"; exit 0; }
[[ $# == 2 ]] || fail "Usage: $0 SITE_DIR LIVE_URL"
site=$(realpath -- "$1")
live=${2%/}
[[ $live =~ ^(https://[a-zA-Z0-9.-]+|http://127\.0\.0\.1:[0-9]+)$ ]] || fail 'Invalid live site URL'
index=main/binary-amd64
kept=$site/dists/stable/$index/by-hash/SHA256
[[ -d $kept ]] || fail 'The new site has no by-hash directory'

scratch=$(mktemp -d)
trap 'gpgconf --homedir "$scratch/gnupg" --kill all 2>/dev/null || true; rm -rf -- "$scratch"' EXIT
mkdir -m 700 "$scratch/gnupg"
# Redirects are not followed. Prints the HTTP status.
get() { curl --silent --show-error --retry 3 --max-time 60 --max-filesize 10000000 --write-out '%{http_code}' --output "$2" "$live/$1"; }

status=$(get dists/stable/InRelease "$scratch/InRelease") || skip 'could not read the live InRelease'
if [[ $status == 404 ]]; then
    printf 'There is no live site yet, so no index files to keep.\n'
    exit 0
fi
[[ $status == 200 ]] || skip "HTTP status $status for the live InRelease"

# The new site's key is the committed one. Use only the text that the signature covers.
gpg --homedir "$scratch/gnupg" --batch --quiet --output "$scratch/keyring.gpg" --dearmor "$site/andbible.asc"
gpgv --quiet --keyring "$scratch/keyring.gpg" --output "$scratch/Release" "$scratch/InRelease" \
    || skip 'the live InRelease is not signed with our key'
rows=$(awk -v index_dir="$index" '
    /^[^ ]/ { hashes = ($1 == "SHA256:") }
    /^ / && hashes && ($3 == index_dir "/Packages" || $3 == index_dir "/Packages.gz") { print $1, $2 }
' "$scratch/Release")
[[ -n $rows ]] || skip 'the live InRelease names no package index'

while read -r digest size; do
    [[ $digest =~ ^[0-9a-f]{64}$ && $size =~ ^[0-9]+$ ]] || skip 'the live InRelease is malformed'
    [[ ! -e $kept/$digest ]] || continue
    file=$scratch/$digest
    status=$(get "dists/stable/$index/by-hash/SHA256/$digest" "$file") || status=none
    if [[ $status != 200 ]] || ! printf '%s  %s\n' "$digest" "$file" | sha256sum --check --status \
        || [[ $(stat -c %s -- "$file") != "$size" ]]; then
        printf '::warning::Live index file %s not kept: missing or different (HTTP status %s)\n' "$digest" "$status"
        continue
    fi
    chmod 644 -- "$file"
    mv -- "$file" "$kept/$digest"
    printf 'Kept the live index file %s\n' "$digest"
done <<< "$rows"
