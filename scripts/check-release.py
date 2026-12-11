"""Inspect the release tarball, then exercise its bundled installer offline."""
import fnmatch
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {'package.json', 'LICENSE', 'README.md', 'adapters/omp/LICENSE-MIT',
            'adapters/omp/essence-hooks.ts', 'install.sh', 'scripts/install-bundled.py',
            'templates/portrait.md', 'examples/settings-hooks.json'}


def check(archive_path, tag):
    manifest = json.loads((ROOT / 'package.json').read_bytes())
    if (not re.fullmatch(r'v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)', tag, re.ASCII)
            or tag != 'v' + manifest['version'] or manifest['name'] != '@thesiclab/essence'
            or manifest['repository']['url'] != 'git+https://github.com/thesiclab/essence.git'):
        raise ValueError('release tag, package version, name or repository does not match')
    tracked = set(subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0'))
    seen = set()
    with tempfile.TemporaryDirectory() as temp, tarfile.open(archive_path, mode='r:gz') as arc:
        for member in arc:
            prefix = 'package/'
            name = member.name.removeprefix(prefix)
            parts = PurePosixPath(name).parts
            if (not member.name.startswith(prefix) or not parts or any(p.startswith('.') for p in parts)
                    or name not in tracked or name in seen or not member.isfile()):
                raise ValueError(f'unexpected archive member: {name}')
            if name not in REQUIRED and not any(
                    name.startswith(p) if p.endswith('/') else fnmatch.fnmatchcase(name, p)
                    for p in manifest['files']):
                raise ValueError(f'not in package allowlist: {name}')
            seen.add(name)
        if missing := REQUIRED - seen:
            raise ValueError(f'missing required files: {sorted(missing)}')
        if json.load(arc.extractfile('package/package.json')) != manifest:
            raise ValueError('packed manifest differs from release manifest')
        arc.extractall(temp, filter='data')
        home = Path(temp) / 'home'
        home.mkdir(mode=0o700)
        subprocess.run(['/bin/bash', 'install.sh', '--harness', 'trailcam', '--bundled-adapter'],
                       cwd=Path(temp) / 'package', env={'HOME': str(home), 'PATH': os.defpath}, check=True)
        stamp = home / '.trailcam/essence/.package-version'
        if stamp.read_text().strip() != manifest['version'] or (home / '.claude').exists():
            raise ValueError('bundled installation did not initialize the expected store')


if __name__ == '__main__':
    check(*sys.argv[1:])
