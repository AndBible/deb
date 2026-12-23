import fnmatch
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.publish = (WORKFLOWS / 'publish.yml').read_text()
        cls.check = (WORKFLOWS / 'check.yml').read_text()

    def test_every_action_and_image_is_pinned(self):
        for text in (self.publish, self.check):
            actions = re.findall(r'^\s*(?:-\s+)?uses:\s*(\S+)', text, re.MULTILINE)
            self.assertTrue(actions)
            for action in actions:
                self.assertRegex(action, r'^[^@]+@[0-9a-f]{40}$')

    def test_every_supported_system_is_smoke_tested_before_the_upload(self):
        upload = self.publish.index('uses: actions/upload-pages-artifact@')
        runs = list(re.finditer(r'scripts/smoke-test\.sh (.*)', self.publish))
        images = []
        for run in runs:
            self.assertLess(run.start(), upload)
            match = re.fullmatch(r'_site "\$VERSION" (\S+)@sha256:([0-9a-f]{64})', run[1])
            self.assertIsNotNone(match, run[1])
            images.append(match[1])
        self.assertEqual(images, ['ubuntu:24.04', 'ubuntu:26.04', 'debian:13'])
        self.assertEqual(len(set(re.findall(r'@sha256:(\S+)', self.publish))), 3)
        self.assertNotIn('continue-on-error', self.publish)

    def test_signing_key_is_in_one_step_only(self):
        self.assertEqual((self.publish + self.check).count('secrets.APT_GPG_PRIVATE_KEY'), 1)
        self.assertRegex(self.publish, r'- name: Sign and assemble the site\n +env:\n'
                         r' +APT_GPG_PRIVATE_KEY: \$\{\{ secrets\.APT_GPG_PRIVATE_KEY \}\}')

    @staticmethod
    def step(text, name):
        return text.split(f'      - name: {name}\n', 1)[1].split('\n      - name:', 1)[0]

    def step_environment(self, text, name):
        block = re.search(r'(?m)^        env:\n((?:          .*\n)+)', self.step(text, name) + '\n')
        return dict(line.strip().split(': ', 1) for line in block[1].splitlines())

    def step_script(self, text, name):
        script = self.step(text, name).split('        run: |\n', 1)[1]
        return '\n'.join(line[10:] for line in script.splitlines())

    def test_values_reach_the_steps(self):
        token = '${{ github.token }}'
        version = {'VERSION': '${{ steps.fetch.outputs.version }}'}
        for name, expected in (
                ('Select the release', {'GITHUB_TOKEN': token, 'TAG': '${{ inputs.tag }}',
                                        'FORCE': '${{ inputs.force }}'}),
                ('Fetch and verify the packages', {'GH_TOKEN': token,
                                                   'PACKAGES': '${{ steps.release.outputs.packages }}'}),
                ('Sign and assemble the site', {'APT_GPG_PRIVATE_KEY': '${{ secrets.APT_GPG_PRIVATE_KEY }}',
                                                'TAG': '${{ steps.release.outputs.tag }}'}),
                *((f'Install, upgrade and start on {system}', version)
                  for system in ('Ubuntu 24.04', 'Ubuntu 26.04', 'Debian 13'))):
            with self.subTest(step=name):
                self.assertEqual(self.step_environment(self.publish, name), expected)
        self.assertEqual(self.step_environment(self.check, 'Dispatch publish'),
                         {'GH_TOKEN': token, 'TAG': '${{ steps.release.outputs.tag }}'})
        # The names above are the ones that the steps write.
        script = (WORKFLOWS.parents[1] / 'scripts/release_info.py').read_text()
        for output in ('packages', 'tag', 'outdated'):
            self.assertIn(f"'{output}': ", script)
        self.assertIn('        id: release\n', self.step(self.publish, 'Select the release'))
        self.assertIn('        id: release\n', self.step(self.check, 'Compare releases'))
        self.assertIn('        id: fetch\n', self.step(self.publish, 'Fetch and verify the packages'))
        self.assertIn("printf 'version=%s\\n'", self.step_script(self.publish, 'Fetch and verify the packages'))

    def test_signing_key_reaches_only_the_import(self):
        script = self.step_script(self.publish, 'Sign and assemble the site')
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            commands = {'gpg': 'cat > "$RECORD/imported"; env > "$RECORD/gpg.env"', 'gpgconf': 'env > "$RECORD/gpgconf.env"',
                        'scripts/make-site.sh': 'env > "$RECORD/make-site.env"; printf "%s\\n" "$@" > "$RECORD/arguments"'}
            (directory / 'scripts').mkdir()
            for name, body in commands.items():
                (directory / name).write_text(f'#!/bin/bash\n{body}\n')
                (directory / name).chmod(0o755)
            env = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}', RECORD=str(directory),
                       RUNNER_TEMP=str(directory), TAG='production-1296', APT_GPG_PRIVATE_KEY='the secret key')
            subprocess.run(['bash', '-eo', 'pipefail', '-c', script], cwd=directory, env=env, check=True)
            self.assertEqual((directory / 'imported').read_text(), 'the secret key')
            self.assertEqual((directory / 'arguments').read_text().split(), ['debs', '_site', 'production-1296'])
            for name in ('gpg', 'make-site', 'gpgconf'):
                self.assertNotIn('the secret key', (directory / f'{name}.env').read_text(), name)
            self.assertEqual(list(directory.glob('apt-gpg.*')), [])
            env.pop('APT_GPG_PRIVATE_KEY')
            self.assertNotEqual(subprocess.run(['bash', '-eo', 'pipefail', '-c', script], cwd=directory, env=env,
                                               capture_output=True).returncode, 0)

    def test_live_index_files_are_kept_before_the_smoke_tests_unless_forced(self):
        step = self.step(self.publish, 'Keep the live index files for clients with a cached InRelease')
        self.assertIn('        if: ${{ !inputs.force }}\n', step)
        self.assertIn('run: scripts/keep-live-index.sh _site https://deb.andbible.org', step)
        order = [self.publish.index(text) for text in ('scripts/make-site.sh', 'scripts/keep-live-index.sh', 'scripts/smoke-test.sh')]
        self.assertEqual(order, sorted(order))

    def test_no_expression_inside_run_blocks(self):
        for text in (self.publish, self.check):
            lines = text.splitlines()
            commands = []
            for index, line in enumerate(lines):
                match = re.match(r'^( *)(?:- +)?run: *(.*)$', line)
                if not match:
                    continue
                indent, command = match.groups()
                if command.startswith('|') or command.startswith('>'):
                    body = []
                    for following in lines[index + 1:]:
                        if following.strip() and len(following) - len(following.lstrip()) <= len(indent):
                            break
                        body.append(following)
                    command += '\n' + '\n'.join(body)
                commands.append(command)
            self.assertTrue(commands)
            for command in commands:
                self.assertNotIn('${{', command)

    def test_publish_build_guards_and_concurrency(self):
        build = self.publish.split('  build:\n', 1)[1].split('\n  deploy:', 1)[0]
        self.assertRegex(build, r"(?m)^    if: github\.ref == 'refs/heads/main'$")
        self.assertRegex(build, r'(?m)^    environment: signing$')
        self.assertRegex(self.publish, r'(?m)^concurrency:\n  group: publish\n  cancel-in-progress: false$')

    def test_select_step_force_is_wired_and_controls_real_shell(self):
        step = self.publish.split('      - name: Select the release\n', 1)[1].split('\n      - name:', 1)[0]
        self.assertRegex(step, r'(?m)^          FORCE: \$\{\{ inputs\.force \}\}$')
        script = step.split('        run: |\n', 1)[1]
        script = '\n'.join(line[10:] for line in script.splitlines())
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'python3'
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CAPTURE"\n')
            fake.chmod(0o755)
            for force in ('true', 'false', '', 'TRUE'):
                with self.subTest(force=force):
                    capture = Path(directory) / f'args-{force}'
                    env = dict(os.environ, PATH=directory + os.pathsep + os.environ['PATH'],
                               CAPTURE=str(capture), FORCE=force, TAG='production-1296')
                    subprocess.run(['bash', '-e', '-c', script], env=env, check=True)
                    args = capture.read_text().splitlines()
                    self.assertIn('--tag=production-1296', args)
                    self.assertEqual('--force' in args, force == 'true')

    def test_push_ignores_non_publishing_changes(self):
        push = self.publish.split('  push:\n', 1)[1].split('  workflow_dispatch:', 1)[0]
        ignored = re.search(r'(?m)^    paths-ignore:\n((?:      - .*\n)+)', push)
        self.assertIsNotNone(ignored)
        patterns = [line.strip()[2:].strip("'\"") for line in ignored.group(1).splitlines()]
        for pattern in ('**.md', 'LICENSE', 'tests/**', '.github/workflows/check.yml'):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, patterns)
        # A change of the withdrawn list must publish.
        self.assertEqual([p for p in patterns if fnmatch.fnmatch('withdrawn.txt', p)], [])

    def test_run_name_is_the_contract(self):
        self.assertIn("run-name: Publish ${{ inputs.tag || 'latest' }}\n", self.publish)

    def test_deploy_needs_build(self):
        self.assertRegex(self.publish, r'(?m)^    needs: build$')

    def test_publish_has_no_schedule_and_check_only_dispatches(self):
        self.assertNotIn('  schedule:', self.publish)
        self.assertIn('  schedule:', self.check)
        self.assertIn('gh workflow run publish.yml --ref main -f tag="$TAG"', self.check)
        self.assertIn("if: steps.release.outputs.outdated == 'true'", self.check)
        self.assertNotRegex(self.check, r'git (commit|push)|scripts/(fetch-debs|make-site)\.sh')

    def test_both_workflows_use_the_official_site(self):
        for text in (self.publish, self.check):
            self.assertEqual(re.findall(r'--site (\S+)', text), ['https://deb.andbible.org'])

    def test_permissions_are_minimal(self):
        def permissions(text):
            return [set(line.strip() for line in block.splitlines())
                    for block in re.findall(r'^\s*permissions:\n((?: +[a-z-]+: [a-z]+\n)+)', text, re.MULTILINE)]
        self.assertEqual(permissions(self.publish), [{'contents: read'}, {'pages: write', 'id-token: write'}])
        self.assertEqual(permissions(self.check), [{'contents: read', 'actions: write'}])
