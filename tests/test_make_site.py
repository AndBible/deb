import gzip
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
TAG = 'production-1296'
URL = 'https://deb.example.org'
INDEX = 'main/binary-amd64'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class Page(HTMLParser):
    """The tags of a page, the text of its inline scripts, and the label and text of its snippets."""

    def __init__(self, text):
        super().__init__()
        self.tags, self.snippets, self.script, self.inside = [], [], '', None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag == 'pre':
            self.snippets.append([dict(attrs).get('data-label'), ''])
        if tag in ('pre', 'script'):
            self.inside = tag

    def handle_endtag(self, tag):
        if tag == self.inside:
            self.inside = None

    def handle_data(self, data):
        if self.inside == 'pre':
            self.snippets[-1][1] += data
        elif self.inside == 'script':
            self.script += data


class SiteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.home = cls.root / 'signing'
        cls.wrong_home = cls.root / 'wrong'
        cls.empty_home = cls.root / 'empty'
        cls.public = cls.root / 'public.asc'
        for home in (cls.home, cls.wrong_home, cls.empty_home):
            home.mkdir(mode=0o700)
            cls.addClassCleanup(subprocess.run, ('gpgconf', '--homedir', home, '--kill', 'all'), check=False)
        for home in (cls.home, cls.wrong_home):
            run('gpg', '--homedir', home, '--batch', '--passphrase', '', '--quick-generate-key',
                f'AndBible apt TEST {home.name}', 'rsa4096', 'sign', 'never')
        run('gpg', '--homedir', cls.home, '--batch', '--armor', '--output', cls.public, '--export')
        cls.private = cls.root / 'private.asc'
        run('gpg', '--homedir', cls.home, '--batch', '--armor', '--output', cls.private, '--export-secret-keys')
        cls.debs = cls.root / 'debs'
        cls.debs.mkdir()
        (cls.debs / 'version').write_text('6.0.1296\n')
        for version in ('6.0.1295', '6.0.1296'):
            cls.package(version)
        cls.site = cls.root / 'site'
        cls.success = cls.make(cls.site)

    @classmethod
    def package(cls, version):
        source = cls.root / f'source-{version}'
        control = source / 'DEBIAN/control'
        icon = source / 'opt/andbible/lib/andbible.png'
        for path in (control, icon):
            path.parent.mkdir(parents=True)
        control.parent.chmod(0o755)  # dpkg-deb refuses the directory of a stricter umask
        icon.write_text(f'icon of {version}')
        control.write_text(f'Package: andbible\nVersion: {version}\nArchitecture: amd64\n'
                           'Maintainer: Test <test@example.org>\nDescription: test\n')
        run('dpkg-deb', '--root-owner-group', '--build', source, cls.debs / f'andbible_{version}_amd64.deb')

    @classmethod
    def make(cls, site, debs=None, tag=TAG, cwd=None, **overrides):
        env = dict(os.environ, GNUPGHOME=str(cls.home), PUBLIC_KEY_FILE=str(cls.public), APT_REPO_URL=URL,
                   SITE_MAX_MB='900')
        env.update(overrides)
        return subprocess.run(['bash', ROOT / 'scripts/make-site.sh', debs or cls.debs, site, tag],
                              env=env, cwd=cwd, text=True, capture_output=True)

    def setUp(self):
        self.assertEqual(self.success.returncode, 0, self.success.stderr)
        self.dist = self.site / 'dists/stable'

    def release_fields(self):
        return dict(re.findall(r'^([A-Za-z-]+): (.*)$', (self.dist / 'Release').read_text(), re.MULTILINE))

    def release_hashes(self):
        section = (self.dist / 'Release').read_text().split('SHA256:\n', 1)[1]
        return [line.split() for line in section.splitlines()]

    def assert_refused(self, name, message, **arguments):
        target = self.root / name
        result = self.make(target, **arguments)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob('.apt-site.*')), [])

    def test_layout_has_exactly_the_documented_files(self):
        by_hash = {f'dists/stable/{INDEX}/by-hash/SHA256/{digest}' for digest, _, _ in self.release_hashes()}
        self.assertEqual(len(by_hash), 2)
        self.assertEqual({str(p.relative_to(self.site)) for p in self.site.rglob('*') if not p.is_dir()}, {
            'dists/stable/InRelease', 'dists/stable/Release', 'dists/stable/Release.gpg',
            f'dists/stable/{INDEX}/Packages', f'dists/stable/{INDEX}/Packages.gz', *by_hash,
            'pool/main/a/andbible/andbible_6.0.1295_amd64.deb', 'pool/main/a/andbible/andbible_6.0.1296_amd64.deb',
            'andbible.asc', 'andbible.sources', 'version.txt', 'icon.png', 'index.html'})
        self.assertEqual((self.site / 'version.txt').read_text(), TAG + '\n')
        self.assertEqual((self.site / 'icon.png').read_text(), 'icon of 6.0.1296')

    def test_relative_paths_work_as_the_workflow_passes_them(self):
        work = self.root / 'relative'
        work.mkdir()
        shutil.copytree(self.debs, work / 'debs')
        result = self.make('_site', debs='debs', cwd=work)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tree(work / '_site').keys(), self.tree(self.site).keys())
        self.assertEqual([path.name for path in work.iterdir() if path.name.startswith('.')], [])

    def test_packages_are_published_unchanged_and_readable(self):
        for name in ('andbible_6.0.1295_amd64.deb', 'andbible_6.0.1296_amd64.deb'):
            self.assertEqual((self.site / 'pool/main/a/andbible' / name).read_bytes(), (self.debs / name).read_bytes())
        for path in (self.site, *self.site.rglob('*')):
            self.assertFalse(path.is_symlink())
            self.assertEqual(path.stat().st_mode & 0o444, 0o444, path)

    def test_release_hashes_match_the_files(self):
        rows = self.release_hashes()
        self.assertEqual({name for _, _, name in rows}, {f'{INDEX}/Packages', f'{INDEX}/Packages.gz'})
        for digest, size, name in rows:
            data = (self.dist / name).read_bytes()
            self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (int(size), digest))
            self.assertEqual((self.dist / INDEX / 'by-hash/SHA256' / digest).read_bytes(), data)
        self.assertEqual(gzip.decompress((self.dist / INDEX / 'Packages.gz').read_bytes()),
                         (self.dist / INDEX / 'Packages').read_bytes())

    def test_release_fields(self):
        fields = self.release_fields()
        for name, value in (('Suite', 'stable'), ('Codename', 'stable'), ('Components', 'main'),
                            ('Architectures', 'amd64'), ('Acquire-By-Hash', 'yes')):
            self.assertEqual(fields[name], value)
        self.assertRegex(fields['Date'], r'^[A-Z][a-z]{2}, \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d (\+0000|UTC)$')
        self.assertNotIn('Valid-Until', fields)

    def test_signatures_verify(self):
        keyring = self.root / 'keyring.gpg'
        run('gpg', '--homedir', self.empty_home, '--batch', '--yes', '--output', keyring, '--dearmor',
            self.site / 'andbible.asc')
        signed = run('gpgv', '--keyring', keyring, '--output', '-', self.dist / 'InRelease')
        self.assertEqual(signed.strip(), (self.dist / 'Release').read_text().strip())
        run('gpgv', '--keyring', keyring, self.dist / 'Release.gpg', self.dist / 'Release')

    def test_signatures_are_verified_before_the_site_appears(self):
        for file, message in (('InRelease', 'InRelease does not verify'), ('Release.gpg', 'Release.gpg does not verify')):
            with self.subTest(file=file):
                commands = self.root / f'fake-{file}'
                commands.mkdir()
                fake = commands / 'gpgv'
                fake.write_text(f'#!/bin/sh\ncase " $* " in *"/{file} "*) exit 1 ;; esac\n')
                fake.chmod(0o755)
                self.assert_refused(f'unverified-{file}', message, PATH=f'{commands}:{os.environ["PATH"]}')

    def keep(self, live, name, serve=True):
        """Publish a new site after the live one, which had other packages; return it and the script's result."""
        debs = self.root / f'debs-{name}'
        debs.mkdir()
        for file in ('version', 'andbible_6.0.1296_amd64.deb'):
            shutil.copy(self.debs / file, debs)
        site = self.root / f'new-{name}'
        self.assertEqual(self.make(site, debs=debs).returncode, 0)
        before = self.tree(site)
        with ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=str(live))) as server:
            url = f'http://127.0.0.1:{server.server_port}'
            thread = Thread(target=server.serve_forever)
            thread.start()
            if not serve:
                server.shutdown()
                server.socket.close()
            try:
                result = subprocess.run(['bash', ROOT / 'scripts/keep-live-index.sh', site, url], text=True,
                                        capture_output=True, env=dict(os.environ, no_proxy='127.0.0.1'))
            finally:
                server.shutdown() if serve else None
                thread.join()
        return site, before, result

    @staticmethod
    def tree(site):
        return {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}

    def live_copy(self, name):
        live = self.root / f'live-{name}'
        shutil.copytree(self.site, live)
        return live

    def test_live_index_files_stay_available_by_hash(self):
        site, before, result = self.keep(self.site, 'kept')
        self.assertEqual(result.returncode, 0, result.stderr)
        added = {k: v for k, v in self.tree(site).items() if k not in before}
        self.assertEqual(set(added), {f'dists/stable/{INDEX}/by-hash/SHA256/{d}' for d, _, _ in self.release_hashes()})
        self.assertEqual({k: self.tree(site)[k] for k in before}, before)
        for path, data in added.items():
            self.assertEqual(hashlib.sha256(data).hexdigest(), Path(path).name)
            self.assertEqual((site / path).stat().st_mode & 0o444, 0o444)

    def test_unverified_live_index_is_never_kept(self):
        def edit(path, old, new):
            data = path.read_bytes()
            self.assertIn(old, data)
            path.write_bytes(data.replace(old, new))
        digest = self.release_hashes()[0][0]
        by_hash = f'dists/stable/{INDEX}/by-hash/SHA256/{digest}'
        tampered = self.live_copy('tampered')
        evil = b'Package: evil\n'
        edit(tampered / 'dists/stable/InRelease', digest.encode(), hashlib.sha256(evil).hexdigest().encode())
        (tampered / Path(by_hash).parent / hashlib.sha256(evil).hexdigest()).write_bytes(evil)
        # gpgv accepts a file with unsigned text in front of the signed block.
        prefixed = self.live_copy('prefixed')
        evil_digest = hashlib.sha256(evil).hexdigest()
        inrelease = prefixed / 'dists/stable/InRelease'
        inrelease.write_text(f'SHA256:\n {evil_digest} {len(evil)} {INDEX}/Packages\n\n' + inrelease.read_text())
        (prefixed / Path(by_hash).parent / evil_digest).write_bytes(evil)
        site, _, result = self.keep(prefixed, 'prefixed')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(evil_digest, {Path(path).name for path in self.tree(site)})
        foreign = self.live_copy('foreign')
        (foreign / 'dists/stable/InRelease').unlink()
        run('gpg', '--homedir', self.wrong_home, '--batch', '--output', foreign / 'dists/stable/InRelease',
            '--clearsign', foreign / 'dists/stable/Release')
        for name, live in (('tampered', tampered), ('foreign', foreign)):
            with self.subTest(name=name):
                site, before, result = self.keep(live, name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('::warning::', result.stdout)
                self.assertEqual(self.tree(site), before)

    def test_live_index_file_with_other_content_is_not_kept(self):
        digests = [digest for digest, _, _ in self.release_hashes()]
        live = self.live_copy('other-content')
        path = live / f'dists/stable/{INDEX}/by-hash/SHA256' / digests[0]
        path.write_bytes(path.read_bytes()[:-1] + b'x')
        site, before, result = self.keep(live, 'other-content')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('::warning::', result.stdout)
        self.assertEqual({Path(k).name for k in self.tree(site).keys() - before.keys()}, {digests[1]})

    def test_missing_or_unreachable_live_site_keeps_nothing(self):
        empty = self.root / 'live-empty'
        empty.mkdir()
        for name, serve, warning in (('not-found', True, False), ('unreachable', False, True)):
            with self.subTest(name=name):
                site, before, result = self.keep(empty, name, serve)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('::warning::' in result.stdout, warning, result.stdout)
                self.assertEqual(self.tree(site), before)

    def test_packages_lists_every_version_with_pool_paths(self):
        paragraphs = (self.dist / INDEX / 'Packages').read_text().strip().split('\n\n')
        found = {}
        for paragraph in paragraphs:
            fields = dict(re.findall(r'^([A-Za-z0-9-]+): (.*)$', paragraph, re.MULTILINE))
            self.assertEqual(fields['Package'], 'andbible')
            data = (self.site / fields['Filename']).read_bytes()
            self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (int(fields['Size']), fields['SHA256']))
            found[fields['Version']] = fields['Filename']
        self.assertEqual(found, {v: f'pool/main/a/andbible/andbible_{v}_amd64.deb' for v in ('6.0.1295', '6.0.1296')})

    def test_source_file_is_the_documented_one(self):
        expected = ('Types: deb\nURIs: {}\nSuites: stable\nComponents: main\nArchitectures: amd64\n'
                    'Signed-By: /etc/apt/keyrings/andbible.asc\n')
        self.assertEqual((self.site / 'andbible.sources').read_text(), expected.format(URL))
        self.assertIn('${APT_REPO_URL:-https://deb.andbible.org}', (ROOT / 'scripts/make-site.sh').read_text())

    def test_landing_page_is_complete(self):
        page = (self.site / 'index.html').read_text()
        self.assertNotRegex(page, r'@[A-Z_]+@')
        fingerprint = next(line.split(':')[9] for line in run(
            'gpg', '--homedir', self.empty_home, '--batch', '--with-colons', '--show-keys',
            self.site / 'andbible.asc').splitlines() if line.startswith('fpr:'))
        self.assertIn(fingerprint, page.replace(' ', ''))
        for text in (f'sudo curl -fsSL -o /etc/apt/keyrings/andbible.asc {URL}/andbible.asc',
                     f'sudo curl -fsSL -o /etc/apt/sources.list.d/andbible.sources {URL}/andbible.sources',
                     'sudo apt update &amp;&amp; sudo apt install andbible', 'sudo apt remove andbible',
                     'Ubuntu 24.04', 'Ubuntu 26.04', 'Debian 13', '6.0.1296'):
            self.assertIn(text, page)

    def test_snippets_are_labelled_and_hold_exactly_the_commands(self):
        add = 'sudo curl -fsSL -o /etc/apt'
        self.assertEqual(Page((self.site / 'index.html').read_text()).snippets, [
            ['install commands', f'{add}/keyrings/andbible.asc {URL}/andbible.asc\n'
                                 f'{add}/sources.list.d/andbible.sources {URL}/andbible.sources\n'
                                 'sudo apt update && sudo apt install andbible'],
            ['update commands', 'sudo apt update && sudo apt upgrade'],
            ['removal commands', 'sudo apt remove andbible\n'
                                 'sudo rm /etc/apt/sources.list.d/andbible.sources /etc/apt/keyrings/andbible.asc']])

    def test_copy_buttons_come_from_an_inline_script_alone(self):
        page = Page((self.site / 'index.html').read_text())
        tags = [tag for tag, _ in page.tags]
        # Without JavaScript there must be no button, so the markup has none.
        self.assertNotIn('button', tags)
        # The favicon is the only linked file, and it is the site's own (its presence is tested with the layout).
        self.assertEqual([attrs for tag, attrs in page.tags if tag == 'link'],
                         [{'rel': 'icon', 'type': 'image/png', 'href': 'icon.png'}])
        self.assertEqual([attrs for tag, attrs in page.tags if tag == 'script'], [{}])
        for text in ('if (!navigator.clipboard', "createElement('button')", "button.type = 'button'",
                     "'aria-label'", "'aria-live', 'polite'", 'writeText(code.textContent.trim())',
                     'selectNodeContents(code)', 'addRange(range)', 'pre.append(button)', "'Copied'", 'setTimeout(',
                     "button.title = 'Copy'", 'stroke="currentColor"', 'aria-hidden="true"'):
            self.assertIn(text, page.script)
        # The button shows an icon only: a text label would end up in the box beside the commands.
        self.assertNotIn('button.textContent', page.script)
        # The box holds the button and reserves room for it, so it never covers a command.
        text = (self.site / 'index.html').read_text()
        self.assertIn('pre.copyable { position:relative; padding-right:2.9rem; }', text)
        # A touch screen keeps :hover after a tap, which would leave the wash on the button.
        self.assertIn('@media (hover:hover) { .copy:hover {', text)

    def apt(self, site, name):
        """Run apt-get update and apt-cache policy against [site]; return the update's result and the policy."""
        apt = self.root / f'apt-{name}'
        for directory in ('lists/partial', 'cache/archives/partial', 'etc/sources.list.d'):
            (apt / directory).mkdir(parents=True)
        (apt / 'status').touch()
        handler = partial(QuietHandler, directory=str(site))
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                source = (site / 'andbible.sources').read_text()
                source = source.replace(URL, f'http://127.0.0.1:{server.server_port}')
                source = source.replace('/etc/apt/keyrings/andbible.asc', str(site / 'andbible.asc'))
                (apt / 'etc/sources.list.d/andbible.sources').write_text(source)
                config = apt / 'apt.conf'
                config.write_text(f'Dir::Etc "{apt}/etc";\nDir::State "{apt}";\nDir::State::lists "{apt}/lists";\n'
                                  f'Dir::State::status "{apt}/status";\nDir::Cache "{apt}/cache";\n'
                                  'APT::Architecture "amd64";\nAPT::Architectures { "amd64"; };\n'
                                  'Acquire::http::Proxy "DIRECT";\nAPT::Update::Error-Mode "any";\n')
                env = dict(os.environ, APT_CONFIG=str(config), LC_ALL='C')
                update = subprocess.run(['apt-get', 'update'], env=env, text=True, capture_output=True)
                return update, run('apt-cache', 'policy', 'andbible', env=env)
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which('apt-get'), 'apt-get is not installed')
    def test_apt_reads_the_site(self):
        update, policy = self.apt(self.site, 'current')
        self.assertEqual(update.returncode, 0, update.stderr)
        self.assertRegex(policy, r'Candidate: 6\.0\.1296\n')
        self.assertIn('6.0.1295', policy)

    @unittest.skipUnless(shutil.which('apt-get'), 'apt-get is not installed')
    def test_apt_update_works_with_a_cached_inrelease_after_a_publish(self):
        # GitHub Pages serves the InRelease of the last publish from its cache for some minutes.
        site, before, result = self.keep(self.site, 'cached')
        self.assertEqual(result.returncode, 0, result.stderr)
        shutil.copy(self.dist / 'InRelease', site / 'dists/stable/InRelease')
        update, _ = self.apt(site, 'cached')
        self.assertEqual(update.returncode, 0, update.stderr)
        for path in self.tree(site).keys() - before.keys():
            (site / path).unlink()
        update, _ = self.apt(site, 'cached-without-kept-files')
        self.assertEqual(update.returncode, 100, 'the kept files are not what makes this work')

    def test_wrong_key_publishes_nothing(self):
        self.assert_refused('wrong-site', 'does not match', GNUPGHOME=str(self.wrong_home))
        self.assert_refused('no-secret-site', 'does not match', GNUPGHOME=str(self.empty_home))
        self.assert_refused('no-public-site', 'public key', PUBLIC_KEY_FILE=str(self.root / 'missing'))

    def test_secret_material_in_public_key_file_is_refused(self):
        self.assert_refused('private-export-site', 'public key', PUBLIC_KEY_FILE=str(self.private))

    def test_committed_public_key_is_the_documented_one(self):
        rows = [line.split(':') for line in run(
            'gpg', '--homedir', self.empty_home, '--batch', '--with-colons', '--show-keys',
            ROOT / 'keys/andbible-apt.asc').splitlines()]
        self.assertEqual([row[0] for row in rows if row[0] != 'uid'], ['pub', 'fpr'])
        documented = re.search(r'fingerprint is `([0-9A-F ]+)`', (ROOT / 'keys/README.md').read_text())
        self.assertEqual(documented[1].replace(' ', ''), rows[1][9])

    def test_oversized_site_is_refused(self):
        self.assert_refused('oversize-site', 'exceeds', SITE_MAX_MB='0')

    def test_existing_destination_is_refused(self):
        target = self.root / 'existing-site'
        target.mkdir()
        (target / 'keep').touch()
        result = self.make(target)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already exists', result.stderr)
        self.assertEqual([p.name for p in target.iterdir()], ['keep'])

    def test_tag_must_match_the_fetched_version(self):
        self.assert_refused('other-tag-site', 'does not match', tag='production-1295')
        self.assert_refused('beta-tag-site', 'production tag', tag='beta-1296')
