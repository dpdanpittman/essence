"""The archive, not the checkout, must work beside the released Trailcam adapter."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


class CompanionTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        home = self.tmp / 'home'
        home.mkdir(mode=0o700)
        self.root = home / '.trailcam'
        self.env = {'HOME': str(home), 'PATH': os.defpath, 'npm_config_cache': str(self.tmp / 'cache')}
        npm = shutil.which('npm')
        node = shutil.which('node')
        self.assertTrue(npm and node, 'The companion packaging check needs npm and Node.js')
        self.env['PATH'] = str(Path(node).parent) + os.pathsep + os.defpath
        result = subprocess.run([npm, 'pack', '--ignore-scripts', '--offline', '--silent', '--pack-destination', self.tmp],
                                cwd=Path(__file__).resolve().parents[1], env=self.env, text=True,
                                capture_output=True, check=True)
        with tarfile.open(self.tmp / result.stdout.strip()) as archive:
            archive.extractall(self.tmp, filter='data')
        self.pkg = self.tmp / 'package'

    def install(self, *args, check=True):
        return subprocess.run(['bash', self.pkg / 'install.sh', '--harness', 'trailcam', '--bundled-adapter', *args],
                              env=self.env, check=check, capture_output=True, text=True)

    def test_clean_install_and_upgrade_keep_user_changes(self):
        self.install('--dry-run')
        self.assertFalse(self.root.exists())
        self.install()
        state = self.root / 'essence'
        self.assertEqual((state / '.package-version').read_text().strip(), json.loads((self.pkg / 'package.json').read_text())['version'])
        self.assertFalse((self.root.parent / '.claude').exists())
        self.assertFalse((self.root / 'agent/extensions/essence-hooks.ts').exists())
        self.assertTrue((self.pkg / 'adapters/omp/LICENSE-MIT').is_file())
        config = self.root / 'essence-hooks.json'
        settings = json.loads(config.read_text())
        self.assertEqual(settings['env']['ESSENCE_SYNTH_RUNNER'], 'trailcam')
        settings['hooks']['Stop'] = []
        config.write_text(json.dumps(settings))
        files = [state / 'portrait.md', state / 'sketchbook/current.md', self.root / 'scripts/note']
        for file in files:
            file.write_text('My edit.\n')
        self.install()
        self.assertEqual(json.loads(config.read_text()), settings)
        self.assertTrue(all(file.read_text() == 'My edit.\n' for file in files))

    def test_unsafe_content_is_not_followed(self):
        (self.root / 'essence').mkdir(parents=True, mode=0o700)
        other = self.tmp / 'other'
        other.write_text('unchanged')
        (self.root / 'essence/portrait.md').symlink_to(other)
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertEqual(other.read_text(), 'unchanged')
        self.assertFalse((self.root / 'essence/.package-version').exists())

    def test_unsupported_runner_never_receives_the_transcript(self):
        self.install()
        runner = self.tmp / 'trailcam'
        runner.write_text('#!/bin/sh\nif [ "$1" = --help ]; then echo "  --print"; else touch "$HOME/sent"; fi\n')
        runner.chmod(0o700)
        log = self.tmp / 'session.jsonl'
        log.write_text('private test conversation')
        env = dict(self.env, PATH=str(self.tmp) + ':' + self.env['PATH'], ESSENCE_SYNTH_RUNNER='trailcam',
                   ESSENCE_DIR=str(self.root / 'essence'))
        p = subprocess.run(['bash', self.root / 'scripts/essence-synthesize.sh', '--wait', '--transcript', log],
                           env=env, text=True, capture_output=True)
        self.assertEqual(p.returncode, 4, p.stderr)
        self.assertFalse((self.root.parent / 'sent').exists())
        self.assertFalse((self.root / 'essence/synth-state.json').exists())
