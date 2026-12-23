import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKE_CURL = '''#!/usr/bin/env bash
# Serve the last argument's file name from $SERVED; fail like curl does if it is not there.
set -eu
printf '%s\\n' "$*" >> "$SERVED/calls"
url=${@: -1}
while [[ $1 != --output ]]; do shift; done
[[ -f $SERVED/${url##*/} ]] || exit 22
cp "$SERVED/${url##*/}" "$2"
'''


# Records its arguments; refuses the attestation of $UNATTESTED like gh does, with an error and status 1.
FAKE_GH = '''#!/usr/bin/env bash
set -eu
printf '%s\\n' "$*" >> "$SERVED/gh-calls"
[[ $1 == attestation && $2 == verify && -s $3 ]] || exit 2
[[ " $* " != *" refs/tags/${UNATTESTED:-none} "* ]] || { echo 'Error: no attestations found' >&2; exit 1; }
'''


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.served = self.temp / 'served'
        self.served.mkdir()
        fake = self.temp / 'bin/curl'
        fake.parent.mkdir()
        fake.write_text(FAKE_CURL)
        fake.chmod(0o755)
        fake = self.temp / 'bin/gh'
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)

    def package(self, build, package='andbible', architecture='amd64', version=None, sha256=None):
        """Serve one small package and return its entry in the packages list."""
        tag = f'production-{build}'
        source = self.temp / f'source-{build}'
        (source / 'DEBIAN').mkdir(parents=True)
        (source / 'DEBIAN').chmod(0o755)  # dpkg-deb refuses the directory of a stricter umask
        (source / 'DEBIAN/control').write_text(
            f'Package: {package}\nVersion: {version or f"6.0.{build}"}\nArchitecture: {architecture}\n'
            'Maintainer: Test <test@example.org>\nDescription: test\n')
        name = f'andbible-desktop-{tag}-amd64.deb'
        subprocess.run(['dpkg-deb', '--root-owner-group', '--build', source, self.served / name],
                       check=True, capture_output=True)
        return dict(tag=tag, build=build, url=f'https://github.com/AndBible/and-bible/releases/download/{tag}/{name}',
                    sha256=sha256 or hashlib.sha256((self.served / name).read_bytes()).hexdigest())

    def fetch(self, packages, unattested='none'):
        env = dict(os.environ, PATH=f'{self.temp}/bin:{os.environ["PATH"]}', SERVED=str(self.served),
                   UNATTESTED=unattested)
        return subprocess.run(['bash', ROOT / 'scripts/fetch-debs.sh', json.dumps(packages), self.temp / 'debs'],
                              env=env, text=True, capture_output=True)

    def assert_refused(self, packages, message, **arguments):
        result = self.fetch(packages, **arguments)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertEqual([p for p in self.temp.rglob('*.deb') if self.served not in p.parents], [])

    def test_valid_pair_is_fetched(self):
        packages = [self.package(1296), self.package(1295)]
        result = self.fetch(packages)
        self.assertEqual(result.returncode, 0, result.stderr)
        debs = self.temp / 'debs'
        self.assertEqual({p.name for p in debs.iterdir()},
                         {'andbible_6.0.1296_amd64.deb', 'andbible_6.0.1295_amd64.deb', 'version'})
        self.assertEqual((debs / 'version').read_text().strip(), '6.0.1296')
        self.assertEqual(hashlib.sha256((debs / 'andbible_6.0.1295_amd64.deb').read_bytes()).hexdigest(),
                         packages[1]['sha256'])
        for call in (self.served / 'calls').read_text().splitlines():
            for option in ('--fail', '--location', '--proto =https', '--retry 3'):
                self.assertIn(option, call)

    def test_every_package_needs_the_attestation_of_the_release_workflow_at_its_tag(self):
        packages = [self.package(1296), self.package(1295)]
        self.assertEqual(self.fetch(packages).returncode, 0)
        calls = [call.split() for call in (self.served / 'gh-calls').read_text().splitlines()]
        self.assertEqual([call[:2] + call[3:] for call in calls], [
            ['attestation', 'verify', '--repo', 'AndBible/and-bible',
             '--signer-workflow', 'AndBible/and-bible/.github/workflows/desktop.yml',
             '--source-ref', f'refs/tags/production-{build}'] for build in (1296, 1295)])

    def test_package_without_the_attestation_is_refused(self):
        packages = [self.package(1296), self.package(1295)]
        for tag in ('production-1296', 'production-1295'):
            with self.subTest(tag=tag):
                self.assert_refused(packages, f'{tag}: no valid build attestation', unattested=tag)

    def test_wrong_digest_is_refused(self):
        good = self.package(1296)
        self.assert_refused([good, self.package(1295, sha256='0' * 64)], 'SHA-256')

    def test_other_package_is_refused(self):
        self.assert_refused([self.package(1296, package='other')], 'package name')

    def test_other_architecture_is_refused(self):
        self.assert_refused([self.package(1296, architecture='arm64')], 'architecture')

    def test_version_of_another_build_is_refused(self):
        for build, version in ((1296, '6.0.1295'), (1295, '6.0.11295'), (1294, '6.0.1294-1')):
            with self.subTest(version=version):
                self.assert_refused([self.package(build, version=version)], 'version')

    def test_failed_download_is_refused(self):
        missing = self.package(1295)
        (self.served / 'andbible-desktop-production-1295-amd64.deb').unlink()
        self.assert_refused([self.package(1296), missing], 'download')

    def test_malformed_list_is_refused(self):
        entry = self.package(1296)
        for packages in ([], {}, [dict(entry, url='http://example.org/x.deb')], [dict(entry, sha256='abc')],
                         [dict(entry, tag='beta-1296')], [dict(entry, build='1296\n1')], [{}]):
            with self.subTest(packages=packages):
                self.assert_refused(packages, 'package list')
