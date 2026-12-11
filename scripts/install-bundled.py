"""Per-user setup for Trailcam's separate Essence package. Called by install.sh."""
import contextlib
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
# Fingerprints from the last standalone Trailcam installer (b51cb5b).
OLD_ADAPTER = 'b2d9ffb2200ad8fbc95f41ea8d68883c8e0ef02e5284a0f88bb2ac91ce3e44db'
OLD_SYNTH = 'cc41d22ccc0530d017761f4515e4afb370de530c82a9d8a71a171edd0eace8e4'


def inspect(path, directory=False):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return False
    correct_type = stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode) and s.st_nlink == 1
    if not correct_type or s.st_uid != os.getuid() or s.st_mode & 0o022:
        raise ValueError(f'unsafe owner, type or permissions: {path}')
    return True


def directory(path):
    home = Path.home()
    if not path.is_absolute() or '..' in path.parts or path == home:
        raise ValueError(f'expected a folder under the user home: {path}')
    relative = path.relative_to(home)
    for parent in (*(home / p for p in reversed(relative.parents)), path):
        inspect(parent, directory=True)


def replace(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(prefix='.essence-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def obj(path):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(f'expected a JSON object in {path}')
    return data


def encode(data):
    return (json.dumps(data, indent=2) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def entries(name, scripts):
    hooks = obj(REPO / 'examples' / name)['hooks']
    prefix = shlex.quote(str(scripts)) + '/'
    for event, groups in hooks.items():
        for group in groups:
            if event == 'SessionStart':
                group['matcher'] = 'startup|resume|compact'
            for hook in group['hooks']:
                hook['command'] = hook['command'].replace('ESSENCE_TZ=YOUR_TIME_ZONE ', '').replace('~/.claude/scripts/', prefix)
    return hooks


def setup(root, dry, tz, person, agent, scope, reread, sources):
    scripts = root / 'scripts'
    config = root / 'essence-hooks.json'
    directory(scripts)
    exists = inspect(config)
    old_config = obj(config) if exists else {}
    settings = copy.deepcopy(old_config) if exists else {'hooks': entries('settings-hooks.json', scripts)}
    env = settings.setdefault('env', {})
    if not isinstance(env, dict):
        raise ValueError('expected an object in essence-hooks.json env')
    state = root / 'essence'
    memory = Path(os.environ.get('ESSENCE_DIR') or env.get('ESSENCE_DIR') or state)
    directory(state)
    # A custom path saved by a user is not permission for automatic updates
    # to enter it. Initialise it only when explicitly supplied on this run.
    seed_memory = memory == state or bool(os.environ.get('ESSENCE_DIR'))
    folders = [scripts, state]
    if seed_memory:
        folders.extend([memory, *(memory / k for k in ('landscapes', 'strokes', 'brushes', 'sketchbook'))])
    for folder in folders:
        directory(folder)
    env['ESSENCE_DIR'] = str(memory)
    env.setdefault('ESSENCE_SYNTH_RUNNER', 'trailcam')
    for key, value in [('TZ', tz), ('PERSON', person), ('AGENT', agent), ('SKETCHBOOK_SCOPE', scope)]:
        if value:
            env['ESSENCE_' + key] = value
    if reread:
        hooks = settings.setdefault('hooks', {})
        for event, groups in entries('settings-hooks-reread.json', scripts).items():
            # Only remove our exact generated group; never remove a custom group.
            kept = [g for g in hooks.get(event, []) if g not in groups]
            hooks[event] = kept + (groups if reread == 'on' else [])
    manifest = state / '.package-files.json'
    previous = obj(manifest) if inspect(manifest) else {}
    stamp = state / '.package-version'
    inspect(stamp)
    version = obj(REPO / 'package.json')['version']
    copies = []
    hashes = {}
    for relative in sources:
        src = REPO / relative
        data = src.read_bytes()
        name = src.name
        hashes[name] = digest(data)
        dst = scripts / name
        if inspect(dst):
            current = digest(dst.read_bytes())
            if current == hashes[name]:
                continue
            baseline = previous.get(name, OLD_SYNTH if name == 'essence-synthesize.sh' else None)
            if current != baseline:
                print(f'kept edited script: {dst}')
                continue
        elif name in previous:
            continue  # a user removed it after installation
        copies.append((dst, data, 0o700))
    for src, dst in [('templates/portrait.md', 'portrait.md'), ('examples/checks-example.json', 'checks.json')]:
        if seed_memory and not inspect(memory / dst):
            copies.append((memory / dst, (REPO / src).read_bytes(), 0o600))
    sketchbook = memory / 'sketchbook'
    current = sketchbook / 'current.md'
    if seed_memory and current.is_symlink():
        target = os.readlink(current)
        if not re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?\.md', target) or not inspect(sketchbook / target):
            raise ValueError('unsafe sketchbook/current.md target')
    elif seed_memory and current.exists():
        raise ValueError('sketchbook/current.md is not a month link')
    elif seed_memory:
        for month in sketchbook.glob('????-??.md'):
            inspect(month)
    directory(root / 'agent' / 'extensions')
    adapter = root / 'agent' / 'extensions' / 'essence-hooks.ts'
    retire = inspect(adapter) and digest(adapter.read_bytes()) in {
        OLD_ADAPTER, digest((REPO / 'adapters/omp/essence-hooks.ts').read_bytes())}
    if dry:
        print(f'would: set up Essence {version} in {root}; preserve user files')
        return
    root.chmod(0o700)
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
    for dst, data, mode in copies:
        replace(dst, data, mode)
    if seed_memory and not current.exists():
        child_env = {**os.environ, 'ESSENCE_DIR': str(memory), 'ESSENCE_TZ': env.get('ESSENCE_TZ', '')}
        subprocess.run([sys.executable, '-I', REPO / 'scripts/sketchbook-rotate', '--init'], env=child_env, check=True)
    if settings != old_config:
        replace(config, encode(settings))
    elif stat.S_IMODE(config.stat().st_mode) != 0o600:
        config.chmod(0o600)
    if previous != hashes:
        replace(manifest, encode(hashes))
    if retire:
        adapter.unlink()  # the identical extension is now built in
    replace(stamp, (version + '\n').encode())
    print(f'Essence {version} ready in {root}')


def main():
    root, dry, *options = sys.argv[1:]
    root = Path(root)
    dry = dry == '1'
    os.umask(0o077)
    directory(root)
    if not dry:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        if root.exists():
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
        setup(root, dry, *options[:5], options[5:])


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f'Essence setup refused: {exc}')
