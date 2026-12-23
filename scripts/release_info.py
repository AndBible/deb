#!/usr/bin/env python3
"""Select public stable builds and guard the live repository against downgrades."""

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

REPOSITORY = 'AndBible/and-bible'
API = f'https://api.github.com/repos/{REPOSITORY}/releases'
TAG = re.compile(r'production-([0-9]{1,10})')
DIGEST = re.compile(r'sha256:([a-fA-F0-9]{64})')
TIMEOUT = 20
WITHDRAWN = Path(__file__).resolve().parents[1] / 'withdrawn.txt'


class ReleaseError(Exception):
    pass


@dataclass(frozen=True)
class Release:
    tag: str
    build: int
    url: str
    sha256: str


def to_release(build: int, name: str, asset: dict) -> Release:
    digest = DIGEST.fullmatch(asset.get('digest') or '')
    if not digest:
        raise ReleaseError(f'{name}: missing or invalid SHA-256 asset digest')
    expected = f'https://github.com/{REPOSITORY}/releases/download/{name}/{asset["name"]}'
    if asset.get('browser_download_url') != expected:
        raise ReleaseError(f'{name}: unexpected asset download URL')
    return Release(name, build, expected, digest[1].lower())


def read_withdrawn(path: Path) -> set[int]:
    """Read the builds that must not be published: one versionCode per line, `#` starts a comment."""
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError) as exc:
        raise ReleaseError(f'Could not read the withdrawn builds: {exc}') from exc
    builds = set()
    for number, line in enumerate(lines, 1):
        entry = line.split('#', 1)[0].strip()
        if not entry:
            continue
        if not re.fullmatch(r'[0-9]{1,10}', entry):
            raise ReleaseError(f'{path.name} line {number}: expected one versionCode, not {entry!r}')
        builds.add(int(entry))
    return builds


def select_releases(releases: list[dict], tag: str | None, with_previous: bool,
                    withdrawn: Collection[int] = ()) -> list[Release]:
    """Return the selected release (highest build unless a tag is given), then at most one previous release.

    A flaw in the selected release is an error. A flawed older release is only skipped, so that it cannot stop
    the new one from being published. Withdrawn builds are never returned.
    """
    if tag is not None and not TAG.fullmatch(tag):
        raise ReleaseError('Expected a production-<versionCode> tag')
    if tag is not None and int(TAG.fullmatch(tag)[1]) in withdrawn:
        raise ReleaseError(f'{tag} is withdrawn; remove it from withdrawn.txt to publish it')
    candidates = []
    for release in releases:
        name = release.get('tag_name', '')
        match = TAG.fullmatch(name)
        if not match or release.get('draft') or release.get('prerelease') or int(match[1]) in withdrawn:
            continue
        filename = f'andbible-desktop-{name}-amd64.deb'
        asset = next((a for a in release['assets']
                      if a.get('name') == filename and a.get('state') == 'uploaded'), None)
        if asset is not None:
            candidates.append((int(match[1]), name, asset))
    candidates.sort(key=lambda row: row[0], reverse=True)
    chosen = next((row for row in candidates if tag in (None, row[1])), None)
    if chosen is None:
        raise ReleaseError(f'No public production release with the amd64.deb package for {tag or "latest"}')
    selected = [to_release(*chosen)]
    if with_previous:
        for row in candidates:
            if row[0] >= chosen[0]:
                continue
            try:
                selected.append(to_release(*row))
                break
            except ReleaseError as exc:
                print(f'Skipping an older release: {exc}', file=sys.stderr)
    return selected


def fetch_releases() -> list[dict]:
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'apt-release-check',
               'X-GitHub-Api-Version': '2022-11-28'}
    if token := os.environ.get('GITHUB_TOKEN'):
        headers['Authorization'] = f'Bearer {token}'
    releases = []
    page = 1
    while True:
        url = f'{API}?per_page=100&page={page}'
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as response:
                data = json.load(response)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise ReleaseError(f'Could not read the GitHub release API: {exc}') from exc
        releases.extend(data)
        if len(data) < 100:
            return releases
        page += 1


def live_build(url: str, opener=urllib.request.urlopen) -> int | None:
    try:
        with opener(f'{url.rstrip("/")}/version.txt', timeout=TIMEOUT) as response:
            if response.status != 200:
                raise ReleaseError(f'Unexpected HTTP status for version.txt: {response.status}')
            expected_bytes = response.length
            body = response.read(128)
            if expected_bytes is not None and len(body) != expected_bytes:
                raise ReleaseError('Incomplete or oversized version.txt response')
            text = body.decode('ascii')
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 404:
            return None
        raise ReleaseError(f'Could not read the live build: {exc}') from exc
    except (OSError, UnicodeError, http.client.HTTPException) as exc:
        raise ReleaseError(f'Could not read the live build: {exc}') from exc
    match = TAG.fullmatch(text[:-1]) if text.endswith('\n') else None
    if not match:
        raise ReleaseError('Live version.txt does not contain one production tag')
    return int(match[1])


def check_not_downgrade(new: int, live: int | None, force: bool) -> None:
    if not force and live is not None and new < live:
        raise ReleaseError(f'Refusing to downgrade the live build from {live} to {new}; use force to roll back')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    select = sub.add_parser('select')
    select.add_argument('--tag')
    select.add_argument('--force', action='store_true')
    select.add_argument('--site', required=True)
    sub.add_parser('check').add_argument('--site', required=True)
    args = parser.parse_args(argv)
    tag = getattr(args, 'tag', None)
    only_selected = args.command == 'check' or args.force
    withdrawn = read_withdrawn(WITHDRAWN)
    selected = select_releases(fetch_releases(), tag, not only_selected, withdrawn)
    build = selected[0]
    if args.command == 'select':
        live = None if args.force else live_build(args.site)
        # Leaving a withdrawn build is a rollback that was asked for.
        check_not_downgrade(build.build, None if live in withdrawn else live, args.force)
        fields = {'tag': build.tag, 'build': build.build, 'packages': json.dumps([vars(r) for r in selected])}
    else:
        live = live_build(args.site)
        fields = {'outdated': str(live is not None and (live < build.build or live in withdrawn)).lower(), 'tag': build.tag}
    output = ''.join(f'{key}={value}\n' for key, value in fields.items())
    if path := os.environ.get('GITHUB_OUTPUT'):
        with open(path, 'a', encoding='utf-8') as file:
            file.write(output)
    else:
        sys.stdout.write(output)


if __name__ == '__main__':
    try:
        main()
    except ReleaseError as error:
        sys.exit(f'Error: {error}')
