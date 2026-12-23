#!/usr/bin/env bash
# Modified by the AndBible project (Apache-2.0); credits in https://github.com/AndBible/deb#credits-and-licence
# As root in a clean system: add the repository as documented, upgrade, start and remove AndBible.
# SITE_URL is the local copy of the site. SMOKE_ROOT is only for the unit tests.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $# == 1 && $1 =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Usage: SITE_URL=http://HOST:PORT $0 VERSION"
[[ ${SITE_URL:-} =~ ^http://[0-9.]+:[0-9]+$ ]] || fail 'SITE_URL must be the local web server'
version=$1
root=${SMOKE_ROOT:-}
export DEBIAN_FRONTEND=noninteractive
unset DISPLAY WAYLAND_DISPLAY
scratch=$(mktemp -d)
user=andbible-smoke
trap 'userdel "$user" >/dev/null 2>&1 || true; rm -rf -- "$scratch"' EXIT
chmod 755 "$scratch"

# Without this mode apt-get update only warns when a repository cannot be read.
update() { apt-get -o APT::Update::Error-Mode=any update; }
installed() { dpkg-query -W -f '${Version}' andbible; }

# The package registers its menu entry with xdg-desktop-menu, which fails without this directory. Every desktop has it;
# a container image does not.
mkdir -p "$root/usr/share/desktop-directories"

update
apt-get install -y curl ca-certificates
source_file=$root/etc/apt/sources.list.d/andbible.sources
curl -fsSL -o "$root/etc/apt/keyrings/andbible.asc" "$SITE_URL/andbible.asc"
curl -fsSL -o "$source_file" "$SITE_URL/andbible.sources"
# The only difference from the documented setup: read the packages from the staged site.
[[ $(grep -c '^URIs: ' "$source_file") == 1 ]] || fail 'Expected exactly one URI in andbible.sources'
sed -i "s|^URIs: .*|URIs: $SITE_URL|" "$source_file"
update

versions=$(apt-cache madison andbible | awk -F'|' '{ gsub(/ /, "", $2); print $2 }')
grep -Fxq "$version" <<< "$versions" || fail "The repository does not offer AndBible $version"
previous=$(grep -Fxv "$version" <<< "$versions" | head -n 1 || true)
if [[ -n $previous ]]; then
    # Install the previous version the way a user does by hand, so that the next step is a real upgrade.
    deb=$scratch/andbible_${previous}_amd64.deb
    curl -fsSL -o "$deb" "$SITE_URL/pool/main/a/andbible/${deb##*/}"
    chmod 644 "$deb"
    apt-get install -y "$deb"
    [[ $(installed) == "$previous" ]] || fail "The local package did not install as $previous"
    rm -- "$deb"
fi
apt-get install -y andbible
[[ $(installed) == "$version" ]] || fail "Expected AndBible $version, but $(installed) is installed"

useradd --home-dir "$scratch/home" --create-home "$user"
for attempt in 1 2 3; do
    status=0
    timeout --kill-after=5s 120s runuser -u "$user" -- env HOME="$scratch/home" \
        "$root/opt/andbible/bin/andbible" > "$scratch/startup.log" 2>&1 || status=$?
    # The launcher can crash when the kernel gives small pipes (https://github.com/AndBible/and-bible/issues/4348).
    # Retry only a death by signal; 137 is the kill at the end of the time limit.
    if (( status < 128 || status == 137 || attempt == 3 )); then break; fi
    printf 'The launcher died with status %s. Retrying (%s of 2).\n' "$status" "$attempt"
done
# Without a display AndBible is expected to exit after initialising the JVM and logging its version.
grep -F 'Startup: Version: ' "$scratch/startup.log" || true
if [[ $status != 0 && $status != 1 ]] || ! grep -Fxq "I/Startup: Version: $version" "$scratch/startup.log"; then
    tail -n 40 "$scratch/startup.log" >&2
    fail "AndBible $version did not start as expected (status $status)"
fi

apt-get remove -y andbible
printf 'AndBible %s installed, started and was removed.\n' "$version"
