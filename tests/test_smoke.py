import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = '6.0.1296'

# One script stands in for every system command; $CASE selects what goes wrong.
FAKE = r'''#!/usr/bin/env bash
set -eu
name=${0##*/}
printf '%s %s\n' "$name" "$*" >> "$STATE/calls"
installed=$STATE/installed
case "$name" in
    apt-get)
        [[ " $* " != *" $FAIL_ON "* ]] || exit 100
        case " $* " in
            *' install '*.deb' '*) echo "$INSTALLS_LOCAL" > "$installed" ;;
            *' install '*' andbible '*) echo "$INSTALLS" > "$installed" ;;
            *' remove '*) rm "$installed" ;;
        esac ;;
    apt-cache) printf '  andbible | %s | http://site stable/main amd64 Packages\n' $VERSIONS ;;
    dpkg-query) cat "$installed" ;;
    curl)
        while [[ $1 != --output && $1 != -o ]]; do shift; done
        mkdir -p "$(dirname "$2")"
        printf 'Types: deb\nURIs: https://deb.andbible.org\nSigned-By: /etc/apt/keyrings/andbible.asc\n' > "$2" ;;
    timeout) exec "$REAL_TIMEOUT" "$@" ;;
    runuser)
        while [[ $1 != -- ]]; do shift; done
        shift
        exec "$@" ;;
    useradd|userdel|chown) ;;
esac
'''
# Each start takes the next word of $STARTS: a signal number, or the exit status after a normal start.
LAUNCHER = r'''#!/usr/bin/env bash
echo start >> "$STATE/starts"
[[ -z ${DISPLAY:-} ]] || exit 3
step=$(cut -d' ' -f"$(wc -l < "$STATE/starts")" <<< "$STARTS")
case "$step" in
    SEGV|ABRT|KILL) kill -"$step" $$ ;;
    silent) echo 'no version here'; exit 1 ;;
    *) echo "I/Startup: Version: $LOGS"; exit "$step" ;;
esac
'''


class SmokeInContainerTest(unittest.TestCase):
    def smoke(self, starts='1', installs=VERSION, logs=VERSION, versions=f'{VERSION} 6.0.1295', fail_on='none',
              installs_local='6.0.1295'):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        commands = temp / 'bin'
        commands.mkdir()
        for name in ('apt-get', 'apt-cache', 'dpkg-query', 'curl', 'timeout', 'runuser', 'useradd', 'userdel', 'chown'):
            (commands / name).write_text(FAKE)
            (commands / name).chmod(0o755)
        self.root = temp / 'root'
        launcher = self.root / 'opt/andbible/bin/andbible'
        launcher.parent.mkdir(parents=True)
        launcher.write_text(LAUNCHER)
        launcher.chmod(0o755)
        self.state = temp / 'state'
        self.state.mkdir()
        (self.state / 'starts').touch()
        env = dict(os.environ, PATH=f'{commands}:{os.environ["PATH"]}', SMOKE_ROOT=str(self.root),
                   SITE_URL='http://172.17.0.1:8765', STATE=str(self.state), STARTS=starts, INSTALLS=installs,
                   LOGS=logs, VERSIONS=versions, FAIL_ON=fail_on, DISPLAY=':0',
                   INSTALLS_LOCAL=installs_local, REAL_TIMEOUT=shutil.which('timeout'))
        result = subprocess.run(['bash', ROOT / 'scripts/smoke-in-container.sh', VERSION], env=env, text=True,
                                capture_output=True)
        self.calls = (self.state / 'calls').read_text().splitlines()
        return result

    def starts(self):
        return len((self.state / 'starts').read_text().splitlines())

    def test_documented_setup_upgrade_start_and_removal(self):
        result = self.smoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        source = (self.root / 'etc/apt/sources.list.d/andbible.sources').read_text()
        self.assertEqual(source, 'Types: deb\nURIs: http://172.17.0.1:8765\nSigned-By: /etc/apt/keyrings/andbible.asc\n')
        self.assertTrue((self.root / 'etc/apt/keyrings/andbible.asc').exists())
        self.assertTrue((self.root / 'usr/share/desktop-directories').is_dir())
        steps = [c for c in self.calls if c.startswith('apt-get')]
        self.assertRegex(steps[-3], r'install .*andbible_6\.0\.1295_amd64\.deb$')
        self.assertRegex(steps[-2], r'install -y andbible$')
        self.assertRegex(steps[-1], r'remove -y andbible$')
        self.assertFalse((self.state / 'installed').exists())

    def test_repository_without_a_previous_version_installs_directly(self):
        result = self.smoke(versions=VERSION)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any('.deb' in call for call in self.calls if call.startswith('apt-get')))

    def test_wrong_installed_version_fails(self):
        self.assertNotEqual(self.smoke(installs='6.0.1295').returncode, 0)
        self.assertEqual(self.starts(), 0)

    def test_previous_version_must_really_be_installed_before_the_upgrade(self):
        result = self.smoke(installs_local='6.0.1290')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('did not install as 6.0.1295', result.stderr)

    def test_every_update_fails_on_any_unreadable_repository(self):
        self.assertEqual(self.smoke().returncode, 0)
        updates = [call for call in self.calls if call.startswith('apt-get') and call.endswith(' update')]
        self.assertEqual(updates, ['apt-get -o APT::Update::Error-Mode=any update'] * 2)

    def test_app_starts_as_an_ordinary_user_with_a_time_limit(self):
        self.assertEqual(self.smoke().returncode, 0)
        launcher = self.root / 'opt/andbible/bin/andbible'
        starts = [call for call in self.calls if call.endswith(str(launcher))]
        self.assertEqual(len(starts), 2, starts)
        self.assertRegex(starts[0], r'^timeout --kill-after=5s 120s runuser -u andbible-smoke -- env HOME=')
        self.assertRegex(starts[1], r'^runuser -u andbible-smoke -- env HOME=')
        self.assertTrue(any(re.match(r'useradd .* andbible-smoke$', call) for call in self.calls))

    def test_time_limit_kill_is_not_retried(self):
        self.assertNotEqual(self.smoke(starts='KILL 1').returncode, 0)
        self.assertEqual(self.starts(), 1)

    def test_version_missing_from_the_repository_fails(self):
        self.assertNotEqual(self.smoke(versions='6.0.1295').returncode, 0)

    def test_startup_line_must_name_the_exact_version(self):
        for case in (dict(starts='silent'), dict(logs='6.0.12960'), dict(logs='6.0.1295')):
            with self.subTest(case=case):
                self.assertNotEqual(self.smoke(**case).returncode, 0)

    def test_unexpected_exit_status_fails_without_a_retry(self):
        self.assertNotEqual(self.smoke(starts='2 1').returncode, 0)
        self.assertEqual(self.starts(), 1)

    def test_failing_apt_get_fails(self):
        for step in ('update', 'install', 'remove'):
            with self.subTest(step=step):
                self.assertNotEqual(self.smoke(fail_on=step).returncode, 0)

    def test_signal_death_is_retried_at_most_twice(self):
        for starts in ('SEGV 1', 'SEGV ABRT 0'):
            with self.subTest(starts=starts):
                result = self.smoke(starts=starts)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.count('Retrying'), len(starts.split()) - 1)
        self.assertNotEqual(self.smoke(starts='SEGV SEGV SEGV 0').returncode, 0)
        self.assertEqual(self.starts(), 3)


class SmokeTest(unittest.TestCase):
    IMAGE = 'debian:13@sha256:' + 'a' * 64

    def smoke(self, status='0', image=IMAGE):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fake = temp / 'docker'
        fake.write_text(r'''#!/usr/bin/env bash
set -eu
if [[ $1 == network ]]; then echo 127.0.0.1; exit; fi
printf '%s\n' "$@" > "$RECORD"
for argument; do [[ $argument != SITE_URL=* ]] || url=${argument#SITE_URL=}; done
printf '%s' "$url" > "$RECORD.url"
curl --noproxy '*' -fsS "$url/version.txt" > "$RECORD.served"
exit "$STATUS"
''')
        fake.chmod(0o755)
        site = temp / 'site'
        site.mkdir()
        (site / 'version.txt').write_text('production-1296\n')
        self.record = temp / 'record'
        return subprocess.run(['bash', ROOT / 'scripts/smoke-test.sh', site, VERSION, image], text=True,
                              env=dict(os.environ, PATH=f'{temp}:{os.environ["PATH"]}', RECORD=str(self.record),
                                       STATUS=status), capture_output=True)

    def test_container_gets_the_served_site_and_the_version(self):
        result = self.smoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        arguments = self.record.read_text().splitlines()
        self.assertEqual(arguments[:2], ['run', '--rm'])
        self.assertIn(self.IMAGE, arguments)
        self.assertEqual(arguments[-1], VERSION)
        self.assertEqual(Path(f'{self.record}.served').read_text(), 'production-1296\n')
        # The server ends with the script.
        url = Path(f'{self.record}.url').read_text()
        self.assertNotEqual(subprocess.run(['curl', '--noproxy', '*', '-s', url]).returncode, 0)

    def test_container_failure_fails(self):
        self.assertNotEqual(self.smoke(status='1').returncode, 0)

    def test_unpinned_image_is_refused(self):
        self.assertNotEqual(self.smoke(image='debian:13').returncode, 0)
        self.assertFalse(self.record.exists())
