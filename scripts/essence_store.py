"""Package-local native store operations. Paths and journal bytes are untrusted."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

try:
    import fcntl
except ImportError:
    fcntl = None

META = '.essence-store.json'
INIT = '.essence-creating'
STAGE = re.compile(r'\.essence-migrate-([0-9a-f]{32})-([0-9a-f]{64})\.part\Z')
MONTH = re.compile(r'[0-9]{4}-(?:0[1-9]|1[0-2])(?:-[0-9]{2})?\.md\Z')
LIMIT_FILES, LIMIT_BYTES = 32768, 256 * 1024 * 1024
TEMPLATE = Path(__file__).resolve().parent.parent / 'templates' / 'portrait.md'


class StoreError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def unsafe():
    raise StoreError('unsafe_store', 'Choose a safe, locally owned store without external links or special files.')


def conflict(message='Store changed since migration.'):
    raise StoreError('conflict', message)


def runtime():
    if (not fcntl or not hasattr(fcntl, 'flock') or not hasattr(os, 'O_NOFOLLOW') or
            not hasattr(os, 'O_DIRECTORY') or not hasattr(os, 'getuid') or
            not {os.open, os.stat, os.mkdir, os.rmdir, os.readlink, os.unlink, os.rename} <= os.supports_dir_fd or
            os.scandir not in os.supports_fd or os.stat not in os.supports_follow_symlinks):
        raise StoreError('unavailable', 'Use Python 3 on a system with directory-relative file access and advisory locks.')


def parts(path):
    if (not isinstance(path, str) or not path.startswith('/') or '\x00' in path or
            any(0xd800 <= ord(c) <= 0xdfff for c in path)):
        raise StoreError('invalid_request', 'Select an absolute store path.')
    names = path[1:].split('/')
    if any(s in ('', '.', '..') for s in names):
        raise StoreError('invalid_request', 'Select a canonical absolute store path.')
    return names


def check_owned(st):
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        unsafe()


@contextmanager
def fd_at(parent, name, flags, mode=0o600):
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=parent)
    except (NotADirectoryError, IsADirectoryError):
        unsafe()
    except OSError as e:
        if e.errno == errno.ELOOP:
            unsafe()
        raise
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def directory(names):
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in names:
            try:
                new = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    unsafe()
                raise
            os.close(fd)
            fd = new
        yield fd
    finally:
        os.close(fd)


@contextmanager
def lock(fd, exclusive):
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        conflict('Store is busy. Try again when the current operation finishes.')
    try:
        yield fd
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


STATE = '.essence-state'
PENDING = 'pending.json'


def check_interrupted(root):
    try:
        with fd_at(root, STATE, os.O_RDONLY | os.O_DIRECTORY) as state:
            private = os.fstat(state)
            if private.st_uid != os.getuid() or private.st_mode & 0o077:
                unsafe()
            os.stat(PENDING, dir_fd=state, follow_symlinks=False)
    except FileNotFoundError:
        return
    conflict('A document transaction was interrupted. Use proposal.recover before reading this store.')


@contextmanager
def open_store(path, exclusive=False, allow_interrupted=False):
    runtime()
    with directory(parts(path)) as root:
        check_owned(os.fstat(root))
        with lock(root, exclusive):
            if not allow_interrupted:
                check_interrupted(root)
            yield root


def private_file(fd, limit):
    st = os.fstat(fd)
    check_owned(st)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
        unsafe()
    return st


def read_at(root, name, limit):
    with fd_at(root, name, os.O_RDONLY) as fd:
        private_file(fd, limit)
        with os.fdopen(fd, 'rb', closefd=False) as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            unsafe()
        return data


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        unsafe()
    return obj


def read_meta(root):
    try:
        raw = read_at(root, META, 4096)
    except FileNotFoundError:
        return None
    try:
        meta = json.loads(raw.decode('utf8'), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        unsafe()
    if not isinstance(meta, dict) or type(meta.get('format')) is not int:
        unsafe()
    if meta['format'] != 1:
        raise StoreError('unsupported_format', 'This engine cannot read this store format.')
    if not isinstance(meta.get('storeId'), str) or not re.fullmatch('[0-9a-f]{32}', meta['storeId']):
        unsafe()
    return meta


def names_at(root):
    with os.scandir(root) as entries:
        names = []
        for entry in entries:
            if len(names) >= LIMIT_FILES:
                unsafe()
            names.append(entry.name)
    return sorted(names)


def journal(names):
    stages = [n for n in names if STAGE.fullmatch(n)]
    if len(stages) > 1:
        unsafe()
    return stages[0] if stages else None


def inventory(root, digest=False, skip=None, path=None):
    """Hash unmodified legacy data only for migration/undo, never for an inspection."""
    docs = {'portrait': 0, 'landscapes': 0, 'months': 0}
    h = hashlib.sha256() if digest else None
    count = size = 0

    def walk(fd, prefix='', depth=0):
        nonlocal count, size
        if depth > 32:
            unsafe()
        for name in names_at(fd):
            if not prefix and (name == META or name == skip):
                continue
            count += 1
            if count > LIMIT_FILES:
                unsafe()
            rel = prefix + name
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if h:
                # Field lengths and type tags separate names, content hashes and links.
                key = os.fsencode(rel)
                h.update(len(key).to_bytes(4, 'big') + key)
            if stat.S_ISLNK(st.st_mode):
                if rel != 'sketchbook/current.md' or st.st_uid != os.getuid():
                    unsafe()
                target = os.readlink(name, dir_fd=fd)
                leaf = target
                if path and target.startswith(path + '/sketchbook/'):
                    leaf = target[len(path + '/sketchbook/'):]
                if not MONTH.fullmatch(leaf):
                    unsafe()
                try:
                    with fd_at(fd, leaf, os.O_RDONLY) as current:
                        private_file(current, LIMIT_BYTES)
                except FileNotFoundError:
                    unsafe()
                if h:
                    h.update(b'L' + hashlib.sha256(os.fsencode(target)).digest())
                continue
            check_owned(st)
            if stat.S_ISDIR(st.st_mode):
                if h:
                    h.update(b'D')
                with fd_at(fd, name, os.O_RDONLY | os.O_DIRECTORY) as sub:
                    check_owned(os.fstat(sub))
                    walk(sub, rel + '/', depth + 1)
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                unsafe()
            if rel == 'portrait.md':
                docs['portrait'] = 1
            elif prefix == 'landscapes/' and name.endswith('.md') and name != 'INDEX.md':
                docs['landscapes'] += 1
            elif prefix == 'sketchbook/' and MONTH.fullmatch(name):
                docs['months'] += 1
            if h:
                with fd_at(fd, name, os.O_RDONLY) as src:
                    before = private_file(src, LIMIT_BYTES - size)
                    file_hash = hashlib.sha256()
                    while True:
                        buf = os.read(src, 65536)
                        if not buf:
                            break
                        size += len(buf)
                        if size > LIMIT_BYTES:
                            unsafe()
                        file_hash.update(buf)
                    after = os.fstat(src)
                    if (before.st_ctime_ns, before.st_size) != (after.st_ctime_ns, after.st_size):
                        conflict('Store changed while it was being read.')
                    h.update(b'F' + file_hash.digest())
    walk(root)
    return docs, h.hexdigest() if h else None


def result(kind, docs):
    return dict(kind=kind, format={'native': 1, 'legacy': 0}.get(kind), writable=kind == 'native',
                migrationRequired=kind == 'legacy', documents=docs)


def inspect_fd(root, path=None):
    meta = read_meta(root)
    names = names_at(root)
    if INIT in names:
        conflict('Creation was interrupted. Choose a new destination and keep this directory for inspection.')
    if journal(names):
        conflict('Migration was interrupted. Resume the explicit migration.')
    # History has an independent lifetime and must not consume the document inventory quota.
    if meta and STATE in names:
        with fd_at(root, STATE, os.O_RDONLY | os.O_DIRECTORY) as state, os.scandir(state) as entries:
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                check_owned(st)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    unsafe()
    docs, _ = inventory(root, skip=STATE if meta else None, path=path)
    if not docs['portrait']:
        if not names:
            return result('empty', docs)
        raise StoreError('not_store', 'The selected directory has no Essence portrait.')
    info = result('native' if meta else 'legacy', docs)
    if meta and 'migration' in meta:
        # If a caller lost its reply after the rename, it can still undo.
        info['migrationId'] = meta['storeId']
    return info


def require_native(root):
    meta = read_meta(root)
    if not meta:
        raise StoreError('not_store', 'An initialized native store is required.')
    names = names_at(root)
    if INIT in names or journal(names):
        conflict('Store initialization is incomplete.')
    return meta


def inspect(args):
    try:
        with open_store(args['path']) as root:
            try:
                return inspect_fd(root, args['path'])
            except FileNotFoundError:
                conflict('Store changed while it was being inspected.')
    except FileNotFoundError:
        return result('missing', {'portrait': 0, 'landscapes': 0, 'months': 0})


def encode(meta):
    return json.dumps(meta, sort_keys=True, separators=(',', ':')).encode('ascii') + b'\n'


def write_bytes(fd, data):
    with os.fdopen(fd, 'wb', closefd=False) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def new_file(root, name, data):
    with fd_at(root, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
        write_bytes(fd, data)


def create(args):
    runtime()
    names = parts(args['path'])
    scope = args['scope']
    if scope not in ('work', 'personal'):
        raise StoreError('invalid_request', 'Choose work or personal scope.')
    template = TEMPLATE.read_bytes()
    with directory(names[:-1]) as parent:
        check_owned(os.fstat(parent))
        try:
            os.mkdir(names[-1], mode=0o700, dir_fd=parent)
        except FileExistsError:
            conflict('Destination exists. Choose a new store path.')
        with fd_at(parent, names[-1], os.O_RDONLY | os.O_DIRECTORY) as root, lock(root, True):
            os.mkdir(INIT, 0o700, dir_fd=root)
            os.fsync(root)
            new_file(root, 'portrait.md', template)
            for folder in ('landscapes', 'strokes', 'brushes', 'sketchbook'):
                os.mkdir(folder, 0o700, dir_fd=root)
            new_file(root, META, encode({'format': 1, 'storeId': uuid.uuid4().hex, 'scope': scope}))
            os.fsync(root)
            os.rmdir(INIT, dir_fd=root)
            os.fsync(root)
            os.fsync(parent)
            return result('native', {'portrait': 1, 'landscapes': 0, 'months': 0})


def migration_meta(identity, digest):
    return {'format': 1, 'storeId': identity, 'migration': {'id': identity, 'before': None, 'documentsHash': digest}}


def migrate(args):
    if type(args['fromFormat']) is not int or args['fromFormat'] != 0:
        raise StoreError('unsupported_format', 'Only legacy format 0 can be migrated.')
    with open_store(args['path'], exclusive=True) as root:
        meta = read_meta(root)  # Check future formats before touching any state.
        names = names_at(root)
        if meta or INIT in names:
            conflict('Store is not a legacy migration candidate.')
        if STATE in names:
            conflict('This legacy store already uses the native transaction directory name.')
        stage = journal(names)
        docs, digest = inventory(root, digest=True, skip=stage, path=args['path'])
        if not docs['portrait']:
            raise StoreError('not_store', 'The selected directory has no Essence portrait.')
        if stage:
            identity, previous = STAGE.fullmatch(stage).groups()
            if previous != digest:
                conflict('Store changed during migration. Preserve the journal and review the changes.')
        else:
            identity = uuid.uuid4().hex
            stage = f'.essence-migrate-{identity}-{digest}.part'
        record = encode(migration_meta(identity, digest))
        if stage not in names:
            new_file(root, stage, record)
        else:
            # The name contains the intended identity and digest. Recovery only
            # completes an exact prefix of the intended metadata, never arbitrary bytes.
            with fd_at(root, stage, os.O_RDWR) as fd:
                private_file(fd, len(record))
                prefix = os.read(fd, len(record) + 1)
                if not record.startswith(prefix):
                    unsafe()
                write_bytes(fd, record[len(prefix):])
        os.fsync(root)
        # The snapshot is the absent marker and a digest of every unchanged user
        # file. Renaming its complete record is the only format commit point.
        os.rename(stage, META, src_dir_fd=root, dst_dir_fd=root)
        os.fsync(root)
        return dict(result('native', docs), migrationId=identity)


def undo(args):
    with open_store(args['path'], exclusive=True) as root:
        meta = require_native(root)
        old = meta.get('migration')
        if not isinstance(old, dict) or type(args['migrationId']) is not str or args['migrationId'] != old.get('id'):
            conflict('This migration does not belong to the selected store.')
        docs, digest = inventory(root, digest=True, path=args['path'])
        if meta != migration_meta(args['migrationId'], digest):
            conflict()
        os.unlink(META, dir_fd=root)
        os.fsync(root)
        return result('legacy', docs)
