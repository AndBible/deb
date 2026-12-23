#!/usr/bin/env bash
# Modified by the AndBible project (Apache-2.0); credits in https://github.com/AndBible/deb#credits-and-licence
# Serve the assembled site on the Docker network and run smoke-in-container.sh in a clean distribution image.
set -euo pipefail

if [[ $# != 3 || ! $2 =~ ^[0-9]+\.[0-9]+\.[0-9]+$ || ! $3 =~ ^[a-z]+:[0-9.]+@sha256:[0-9a-f]{64}$ ]]; then
    printf 'Usage: %s SITE_DIR VERSION IMAGE:TAG@sha256:DIGEST\n' "$0" >&2
    exit 2
fi
site=$(realpath -- "$1")
version=$2 image=$3
src=$(cd -- "$(dirname -- "$0")" && pwd)

scratch=$(mktemp -d)
server=
trap '[[ -z $server ]] || kill "$server" 2>/dev/null || true; rm -rf -- "$scratch"' EXIT

# The host's address on the default bridge network is reachable from the container, but not from outside.
address=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
python3 -I - "$site" "$address" "$scratch/port" 2> "$scratch/server.log" <<'PY' &
import os
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

site, address, port_file = sys.argv[1:]
server = ThreadingHTTPServer((address, 0), partial(SimpleHTTPRequestHandler, directory=site))
with open(port_file + '.new', 'w') as file:
    file.write(str(server.server_port))
os.rename(port_file + '.new', port_file)
server.serve_forever()
PY
server=$!
for _ in {1..100}; do
    [[ ! -s $scratch/port ]] || break
    sleep 0.1
done
if [[ ! -s $scratch/port ]]; then
    cat "$scratch/server.log" >&2
    printf 'The local web server did not start\n' >&2
    exit 1
fi

docker run --rm --env "SITE_URL=http://$address:$(<"$scratch/port")" \
    --volume "$src/smoke-in-container.sh:/smoke-in-container.sh:ro" \
    "$image" bash /smoke-in-container.sh "$version"
printf 'Smoke test passed for AndBible %s on %s.\n' "$version" "${image%@*}"
