#!/usr/bin/env bash
# Download the selected release packages and verify each one against the release, its build attestation and its own
# control data. gh needs a token, but no permission: the attestations are public.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $# == 2 ]] || fail "Usage: $0 PACKAGES_JSON OUT_DIR"
out=$2
[[ ! -e $out && ! -L $out ]] || fail 'The output directory already exists'

# One line per package: tag, build, URL, digest. The selected release comes first.
rows=$(python3 -I - "$1" <<'PY'
import json
import re
import sys

PATTERNS = {'tag': r'production-[0-9]{1,10}', 'build': r'[0-9]{1,10}',
            'url': r'https://[A-Za-z0-9._/-]+\.deb', 'sha256': r'[0-9a-f]{64}'}
try:
    packages = json.loads(sys.argv[1])
    assert isinstance(packages, list) and packages
    for package in packages:
        row = [str(package[key]) for key in PATTERNS]
        assert all(re.fullmatch(pattern, value) for pattern, value in zip(PATTERNS.values(), row))
        assert row[0] == f'production-{row[1]}'
        print(*row)
except (AssertionError, KeyError, TypeError, ValueError):
    sys.exit(1)
PY
) || fail 'Invalid package list'

# Stage next to the destination and leave nothing behind on failure.
mkdir -p -- "$(dirname -- "$out")"
staging=$(mktemp -d -- "$(dirname -- "$out")/.debs.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT
while read -r tag build url sha256; do
    deb=$staging/download
    curl --fail --location --proto =https --retry 3 --silent --show-error --output "$deb" "$url" \
        || fail "$tag: the download failed"
    printf '%s  %s\n' "$sha256" "$deb" | sha256sum --check --status || fail "$tag: SHA-256 mismatch"
    # The digest comes from the same release as the file. Only the attestation proves that our workflow built it.
    gh attestation verify "$deb" --repo AndBible/and-bible \
        --signer-workflow AndBible/and-bible/.github/workflows/desktop.yml --source-ref "refs/tags/$tag" \
        || fail "$tag: no valid build attestation"
    [[ $(dpkg-deb --field "$deb" Package) == andbible ]] || fail "$tag: unexpected package name"
    [[ $(dpkg-deb --field "$deb" Architecture) == amd64 ]] || fail "$tag: unexpected architecture"
    version=$(dpkg-deb --field "$deb" Version)
    [[ $version =~ ^[0-9]+\.[0-9]+\.$build$ ]] || fail "$tag: unexpected version $version"
    mv -- "$deb" "$staging/andbible_${version}_amd64.deb"
    [[ -s $staging/version ]] || printf '%s\n' "$version" > "$staging/version"
    printf 'Fetched AndBible %s\n' "$version"
done <<< "$rows"
chmod a+rx -- "$staging"
mv -T -- "$staging" "$out"
