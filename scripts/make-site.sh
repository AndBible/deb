#!/usr/bin/env bash
# Modified by the AndBible project (Apache-2.0); credits in https://github.com/AndBible/deb#credits-and-licence
# Turn the fetched packages into a signed apt repository with its landing page.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $# == 3 ]] || fail "Usage: $0 DEB_DIR SITE_DIR TAG"
src=$(cd -- "$(dirname -- "$0")/.." && pwd)
debs=$(realpath -- "$1")
site=$2 tag=$3
url=${APT_REPO_URL:-https://deb.andbible.org}
url=${url%/}
public=${PUBLIC_KEY_FILE:-$src/keys/andbible-apt.asc}
max_mb=${SITE_MAX_MB:-900}
[[ $tag =~ ^production-([0-9]{1,10})$ ]] || fail 'Expected a production tag'
version=$(<"$debs/version")
[[ $version =~ ^[0-9]+\.[0-9]+\.${BASH_REMATCH[1]}$ ]] || fail 'The fetched version does not match the tag'
[[ -f $debs/andbible_${version}_amd64.deb ]] || fail 'The package of the selected version is missing'
[[ $url =~ ^(https://[a-zA-Z0-9.-]+|http://127\.0\.0\.1)(:[0-9]+)?(/[a-zA-Z0-9._/-]+)?$ ]] || fail 'Invalid site URL'
[[ $max_mb =~ ^(0|[1-9][0-9]{0,5})$ ]] || fail 'Invalid site size limit in MB'
[[ -n ${GNUPGHOME:-} && -d $GNUPGHOME ]] || fail 'GNUPGHOME must point to the signing keyring'
[[ -s $public ]] || fail 'The repository public key is missing'
[[ ! -e $site && ! -L $site ]] || fail 'Site destination already exists'

# Require exactly one public primary key. Always export the public key from GnuPG,
# never copy the input directly into the site, even when it came from keys/.
public_info=$(gpg --batch --with-colons --show-keys -- "$public") || fail 'Cannot read the repository public key'
key=$(awk -F: '
    $1 == "pub" { count++; primary=1 }
    $1 == "sec" || $1 == "ssb" { bad=1 }
    $1 == "fpr" && primary { key=$10; primary=0 }
    END { if (count != 1 || bad || !key) exit 1; print key }
' <<< "$public_info") || fail 'Expected exactly one repository public key, not secret material'
secret_info=$(gpg --batch --with-colons --list-secret-keys)
secret=$(awk -F: '
    $1 == "sec" { count++; primary=1 }
    $1 == "fpr" && primary { key=$10; primary=0 }
    END { if (count == 1) print key }
' <<< "$secret_info")
[[ -n $secret && $secret == "$key" ]] || fail 'The secret signing key does not match the committed public key'

# Stage next to the destination and leave no partial site on failure.
mkdir -p -- "$(dirname -- "$site")"
staging=$(mktemp -d -- "$(dirname -- "$site")/.apt-site.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT
pool=pool/main/a/andbible
dist=$staging/dists/stable
index=main/binary-amd64
mkdir -p -- "$staging/$pool" "$dist/$index/by-hash/SHA256"
cp -- "$debs"/andbible_*_amd64.deb "$staging/$pool/"

# -m lists every version, not only the newest one.
(cd -- "$staging" && dpkg-scanpackages --multiversion pool > "$dist/$index/Packages")
gzip -9 --no-name --keep "$dist/$index/Packages"
# There is deliberately no Valid-Until: releases are irregular, and an expired date breaks `apt update` for every user.
{
    printf '%s\n' 'Origin: AndBible' 'Label: AndBible' 'Suite: stable' 'Codename: stable' \
        "Date: $(LC_ALL=C date -u '+%a, %d %b %Y %H:%M:%S +0000')" 'Architectures: amd64' 'Components: main' \
        'Description: Official AndBible packages' 'Acquire-By-Hash: yes' 'SHA256:'
    for file in "$index/Packages" "$index/Packages.gz"; do
        digest=$(sha256sum < "$dist/$file" | cut -d' ' -f1)
        cp -- "$dist/$file" "$dist/$index/by-hash/SHA256/$digest"
        printf ' %s %s %s\n' "$digest" "$(stat -c %s -- "$dist/$file")" "$file"
    done
} > "$dist/Release"

gpg --batch --armor --export "$key" > "$staging/andbible.asc"
sign=(gpg --batch --local-user "$key" --digest-algo SHA512)
"${sign[@]}" --output "$dist/InRelease" --clearsign "$dist/Release"
"${sign[@]}" --armor --output "$dist/Release.gpg" --detach-sign "$dist/Release"
# Verify with the published key alone, as apt will.
gpg --batch --output "$staging/keyring.gpg" --dearmor "$staging/andbible.asc"
gpgv --quiet --keyring "$staging/keyring.gpg" "$dist/InRelease" || fail 'InRelease does not verify'
gpgv --quiet --keyring "$staging/keyring.gpg" "$dist/Release.gpg" "$dist/Release" || fail 'Release.gpg does not verify'
rm -- "$staging/keyring.gpg"

dpkg-deb --fsys-tarfile "$debs/andbible_${version}_amd64.deb" \
    | tar --extract --to-stdout ./opt/andbible/lib/andbible.png > "$staging/icon.png"
fingerprint=$(printf '%s' "$key" | sed 's/..../& /g; s/ $//')
expand() {
    sed -e "s|@APT_REPO_URL@|$url|g" -e "s|@FINGERPRINT@|$fingerprint|g" -e "s|@VERSION@|$version|g" "$1" > "$2"
    if grep -Eq '@[A-Z_]+@' "$2"; then fail "Unexpanded placeholder in $1"; fi
}
expand "$src/andbible.sources.in" "$staging/andbible.sources"
expand "$src/site/index.html.in" "$staging/index.html"
printf '%s\n' "$tag" > "$staging/version.txt"
for path in icon.png andbible.asc dists/stable/InRelease dists/stable/Release.gpg; do
    [[ -s $staging/$path ]] || fail "Missing site file: $path"
done
[[ -z $(find "$staging" -type l -print -quit) ]] || fail 'The site must not contain symbolic links'
bytes=$(du -sb -- "$staging" | cut -f1)
(( bytes <= max_mb * 1000000 )) || fail "Site size ($bytes bytes) exceeds $max_mb MB"
chmod -R a+rX -- "$staging"
mv -T -- "$staging" "$site"
printf 'Site for AndBible %s: %s bytes\n' "$version" "$bytes"
