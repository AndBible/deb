import io
import json
import ssl
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread


class Response(io.BytesIO):
    status = 200
    length = None

from scripts import release_info as info


def release(build, *, tag=None, complete=True, digest='sha256:' + 'a' * 64, draft=False, prerelease=False, url=None):
    tag = tag or f'production-{build}'
    name = f'andbible-desktop-{tag}-amd64.deb'
    return dict(tag_name=tag, draft=draft, prerelease=prerelease, assets=[dict(
        name=name, state='uploaded', digest=digest, browser_download_url=url or
        f'https://github.com/AndBible/and-bible/releases/download/{tag}/{name}')]
        if complete else [dict(name='android.apk')])


def select(releases, tag):
    return info.select_releases(releases, tag, with_previous=False)[0]


def builds(releases, tag=None, with_previous=True):
    return [r.build for r in info.select_releases(releases, tag, with_previous)]


COMMITTED_WITHDRAWN = info.WITHDRAWN


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        # The publish job runs these tests first: withdrawing a build that they use must not stop the rollback.
        empty = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'withdrawn.txt'
        empty.touch()
        self.enterContext(patch.object(info, 'WITHDRAWN', empty))
        self.withdrawn = empty

    def test_previous_is_highest_complete_build_below_selected(self):
        releases = [release(n) for n in (1290, 1295, 1296)]
        self.assertEqual(builds(releases, 'production-1296'), [1296, 1295])
        self.assertEqual(builds(releases, 'production-1295'), [1295, 1290])
        self.assertEqual(builds(releases, 'production-1290'), [1290])

    def test_order_is_by_build_not_by_date(self):
        # GitHub lists the newest release first; 1295 was published after 1296 here.
        self.assertEqual(builds([release(1295), release(1296)]), [1296, 1295])

    def test_incomplete_previous_is_skipped(self):
        for broken in (release(1295, complete=False), release(1295, digest=None),
                       release(1295, url='https://example.org/release.deb'), release(1295, prerelease=True)):
            with self.subTest(broken=broken):
                self.assertEqual(builds([release(1296), broken, release(1290)]), [1296, 1290])
                self.assertEqual(builds([release(1296), broken]), [1296])

    def test_selected_release_without_digest_fails(self):
        for tag in (None, 'production-1296'):
            with self.subTest(tag=tag), self.assertRaisesRegex(info.ReleaseError, 'digest'):
                info.select_releases([release(1295), release(1296, digest=None)], tag, True)

    def test_force_returns_only_the_selected_release(self):
        releases = [release(1296), release(1295)]
        self.assertEqual(builds(releases, with_previous=False), [1296])
        for args, expected in ((['--force'], [1296]), ([], [1296, 1295])):
            with (self.subTest(args=args), patch.object(info, 'fetch_releases', return_value=releases),
                  patch.object(info, 'live_build', return_value=None),
                  patch.dict('os.environ', {'GITHUB_OUTPUT': ''}), redirect_stdout(io.StringIO()) as out):
                info.main(['select', *args, '--site', 'https://example.org'])
                fields = dict(line.split('=', 1) for line in out.getvalue().splitlines())
                self.assertEqual((fields['tag'], fields['build']), ('production-1296', '1296'))
                packages = json.loads(fields['packages'])
                self.assertEqual([p['build'] for p in packages], expected)
                self.assertEqual(set(packages[0]), {'tag', 'build', 'url', 'sha256'})

    def test_withdrawn_builds_are_skipped(self):
        releases = [release(n) for n in (1296, 1295, 1294)]
        for withdrawn, expected in (({1296}, [1295, 1294]), ({1295}, [1296, 1294]), ({1296, 1295}, [1294])):
            with self.subTest(withdrawn=withdrawn):
                self.assertEqual([r.build for r in info.select_releases(releases, None, True, withdrawn)], expected)

    def test_explicit_withdrawn_tag_is_an_error(self):
        with self.assertRaisesRegex(info.ReleaseError, r'production-1296 is withdrawn.*withdrawn\.txt'):
            info.select_releases([release(1296), release(1295)], 'production-1296', False, {1296})

    def test_withdrawn_list_format(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'withdrawn.txt'
            path.write_text('# comment\n\n1296\n  1290  # crashes at start\n')
            self.assertEqual(info.read_withdrawn(path), {1296, 1290})
            for text in ('production-1296\n', '1296 1295\n', '-1\n', '12x\n'):
                path.write_text(text)
                with self.subTest(text=text), self.assertRaisesRegex(info.ReleaseError, 'line 1'):
                    info.read_withdrawn(path)
            path.unlink()
            with self.assertRaisesRegex(info.ReleaseError, 'withdrawn'):
                info.read_withdrawn(path)

    def test_committed_withdrawn_list_is_valid(self):
        self.assertEqual(COMMITTED_WITHDRAWN, Path(__file__).resolve().parents[1] / 'withdrawn.txt')
        info.read_withdrawn(COMMITTED_WITHDRAWN)

    def run_main(self, args, live, withdrawn, builds=(1296, 1295, 1294)):
        with (patch.object(info, 'fetch_releases', return_value=[release(n) for n in builds]),
              patch.object(info, 'live_build', return_value=live),
              patch.object(info, 'read_withdrawn', return_value=set(withdrawn)),
              patch.dict('os.environ', {'GITHUB_OUTPUT': ''}), redirect_stdout(io.StringIO()) as out):
            info.main([*args, '--site', 'https://example.org'])
        return dict(line.split('=', 1) for line in out.getvalue().splitlines())

    def test_withdrawing_the_live_build_rolls_back_without_force(self):
        fields = self.run_main(['select'], live=1296, withdrawn=[1296])
        self.assertEqual([p['build'] for p in json.loads(fields['packages'])], [1295, 1294])
        self.assertEqual(self.run_main(['check'], 1296, [1296]), {'outdated': 'true', 'tag': 'production-1295'})
        self.assertEqual(self.run_main(['select', '--tag=production-1295'], 1296, [1296])['tag'], 'production-1295')

    def test_the_withdrawn_file_is_what_main_reads(self):
        self.withdrawn.write_text('1296\n')
        with (patch.object(info, 'fetch_releases', return_value=[release(1296), release(1295)]),
              patch.object(info, 'live_build', return_value=1296),
              patch.dict('os.environ', {'GITHUB_OUTPUT': ''}), redirect_stdout(io.StringIO()) as out):
            info.main(['select', '--site', 'https://example.org'])
        self.assertIn('tag=production-1295\n', out.getvalue())

    def test_other_withdrawn_builds_do_not_allow_a_downgrade(self):
        with self.assertRaisesRegex(info.ReleaseError, 'downgrade'):
            self.run_main(['select', '--tag=production-1294'], live=1296, withdrawn=[1295])
        self.assertEqual(self.run_main(['check'], 1296, [1295])['outdated'], 'false')

    def test_force_does_not_publish_a_withdrawn_build(self):
        self.assertEqual(self.run_main(['select', '--force'], None, [1296])['tag'], 'production-1295')
        with self.assertRaisesRegex(info.ReleaseError, 'withdrawn'):
            self.run_main(['select', '--force', '--tag=production-1296'], None, [1296])

    def test_every_page_of_releases_is_read(self):
        pages = [[release(n) for n in range(1300, 1200, -1)], [release(1200)]]
        requested = []

        def opener(request, **kwargs):
            requested.append(request.full_url)
            return Response(json.dumps(pages[len(requested) - 1]).encode())
        with patch.object(info.urllib.request, 'urlopen', opener):
            self.assertEqual(len(info.fetch_releases()), 101)
        self.assertRegex(requested[1], r'page=2$')

    def test_picks_highest_build_not_first_listed(self):
        self.assertEqual(select([release(n) for n in (1295, 1297, 1296)], None).build, 1297)

    def test_skips_newest_release_without_the_package(self):
        self.assertEqual(select([release(1297, complete=False), release(1296)], None).build, 1296)

    def test_ignores_beta_test_draft_and_prerelease(self):
        releases = [release(1), release(2, draft=True), release(3, prerelease=True),
                    release(4, tag='beta-4'), release(5, tag='test-5')]
        self.assertEqual(select(releases, None).build, 1)

    def test_incomplete_upload_is_skipped(self):
        partial = release(1297, digest=None)
        partial['assets'][0]['state'] = 'starter'
        self.assertEqual(select([release(1296), partial], None).build, 1296)
        with self.assertRaisesRegex(info.ReleaseError, 'amd64.deb'):
            select([partial], 'production-1297')

    def test_explicit_tag_is_used(self):
        self.assertEqual(select([release(1296), release(1295)], 'production-1295').build, 1295)

    def test_explicit_tag_without_package_is_an_error(self):
        with self.assertRaisesRegex(info.ReleaseError, 'amd64.deb'):
            select([release(1296), release(1295, complete=False)], 'production-1295')

    def test_beta_tag_is_an_error(self):
        for tag in ('beta-1293', 'production-', 'production-1x'):
            with self.subTest(tag=tag), self.assertRaises(info.ReleaseError):
                select([release(1296)], tag)

    def test_missing_or_malformed_digest_is_an_error(self):
        for digest in (None, 'sha512:' + 'a' * 64, 'sha256:abc'):
            with self.subTest(digest=digest), self.assertRaisesRegex(info.ReleaseError, 'digest'):
                select([release(1295), release(1296, digest=digest)], None)

    def test_unexpected_download_url_is_an_error(self):
        with self.assertRaisesRegex(info.ReleaseError, 'URL'):
            select([release(1296, url='https://example.org/release.deb')], None)

    def test_live_build_404_is_none(self):
        def missing(url, **kwargs):
            raise HTTPError(url, 404, 'not found', {}, None)
        self.assertIsNone(info.live_build('https://example.org/', missing))

    def test_live_build_500_and_timeout_and_garbage_raise(self):
        for error in (HTTPError('https://example.org', 500, 'server error', {}, None), TimeoutError(),
                      URLError(ssl.SSLError('TLS failed'))):
            def unavailable(*args, **kwargs):
                raise error
            with self.subTest(error=error), self.assertRaises(info.ReleaseError):
                info.live_build('https://example.org', unavailable)
        for data in (b'garbage', b'production-1296\nproduction-1295\n', b'\xff'):
            with self.subTest(data=data), self.assertRaises(info.ReleaseError):
                info.live_build('https://example.org', lambda *a, **k: Response(data))

    def test_live_build_refuses_a_truncated_or_partial_http_response(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(206 if self.path.startswith('/partial') else 200)
                self.send_header('Content-Length', '16')
                self.end_headers()
                self.wfile.write(b'production-1296\n' if self.path.startswith('/partial') else b'production-1296')

            def log_message(self, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                for path in ('/truncated', '/partial'):
                    with self.subTest(path=path), self.assertRaises(info.ReleaseError):
                        info.live_build(f'http://127.0.0.1:{server.server_port}{path}', urlopen)
            finally:
                server.shutdown()
                thread.join()

    def test_live_build_reads_the_tag(self):
        self.assertEqual(info.live_build('https://example.org/', lambda *a, **k: Response(b'production-1296\n')), 1296)

    def test_lower_build_is_refused(self):
        with self.assertRaisesRegex(info.ReleaseError, 'downgrade'):
            info.check_not_downgrade(1295, 1296, False)

    def test_same_build_is_allowed(self):
        info.check_not_downgrade(1296, 1296, False)

    def test_force_allows_lower_build_without_reading_live(self):
        with (patch.object(info, 'fetch_releases', return_value=[release(1295)]),
              patch.object(info, 'live_build', side_effect=AssertionError('live site read')),
              patch.dict('os.environ', {'GITHUB_OUTPUT': ''}), redirect_stdout(io.StringIO()) as out):
            info.main(['select', '--force', '--site', 'https://example.org'])
        self.assertIn('tag=production-1295\n', out.getvalue())
        info.check_not_downgrade(1295, 1296, True)

    def test_select_refuses_when_live_build_is_newer(self):
        with (patch.object(info, 'fetch_releases', return_value=[release(1295)]),
              patch.object(info, 'live_build', return_value=1296),
              patch.dict('os.environ', {'GITHUB_OUTPUT': ''}),
              self.assertRaisesRegex(info.ReleaseError, 'downgrade')):
            info.main(['select', '--site', 'https://example.org'])

    def test_check_compares_live_build_to_selected_release(self):
        for live, expected in ((1295, 'true'), (1296, 'false'), (1297, 'false')):
            with (self.subTest(live=live),
                  patch.object(info, 'fetch_releases', return_value=[release(1296)]),
                  patch.object(info, 'live_build', return_value=live),
                  patch.dict('os.environ', {'GITHUB_OUTPUT': ''}), redirect_stdout(io.StringIO()) as out):
                info.main(['check', '--site', 'https://example.org'])
                self.assertEqual(out.getvalue(), f'outdated={expected}\ntag=production-1296\n')

    def test_check_is_not_outdated_before_first_publish(self):
        with (patch.object(info, 'fetch_releases', return_value=[release(1296)]),
              patch.object(info, 'live_build', return_value=None),
              patch.dict('os.environ', {'GITHUB_OUTPUT': ''}), redirect_stdout(io.StringIO()) as out):
            info.main(['check', '--site', 'https://example.org'])
        self.assertEqual(out.getvalue(), 'outdated=false\ntag=production-1296\n')
