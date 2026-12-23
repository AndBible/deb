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
