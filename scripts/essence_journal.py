"""Private, redo-free file transactions. Rename of the journal to an event is commit."""
from contextlib import contextmanager
import json
import os
import re
import stat

from essence_platform import acl_grants, exclusive_rename
from essence_store import PENDING as JOURNAL, STATE, StoreError, check_owned, fd_at, new_file, unsafe
from essence_proposal import DIGEST, DOCUMENT, read_regular
from essence_proposal_schema import MAX_PORTRAIT, compact, digest

SCRATCH = 'write.part'
EVENT = re.compile(r'event-[0-9]{16}\.json\Z')
HASH = re.compile(r'[0-9a-f]{64}\Z')
FILES = {'portrait': (DOCUMENT, MAX_PORTRAIT), 'digest': (DIGEST, 256)}
MAX_EVENT = 32768


def conflict():
    raise StoreError('conflict', 'Store contents changed. No newer edits will be overwritten.')


def check_private(st):
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        unsafe()


@contextmanager
def state(root, create):
    try:
        if create:
            try:
                os.mkdir(STATE, 0o700, dir_fd=root)
                os.fsync(root)
            except FileExistsError:
                pass
        handle = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    except NotADirectoryError:
        unsafe()
    try:
        st = os.fstat(handle)
        check_private(st)
        if acl_grants(handle) or st.st_dev != os.fstat(root).st_dev:
            unsafe()
        yield handle
    finally:
        os.close(handle)


def private_read(db, name, limit, optional=False):
    try:
        with fd_at(db, name, os.O_RDONLY) as fd:
            st = os.fstat(fd)
            check_private(st)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
                unsafe()
            with os.fdopen(fd, 'rb', closefd=False) as f:
                raw = f.read(limit+1)
            if len(raw) > limit:
                unsafe()
            return raw
    except FileNotFoundError:
        if optional:
            return None
        unsafe()


def clear_scratch(db):
    try:
        st = os.stat(SCRATCH, dir_fd=db, follow_symlinks=False)
    except FileNotFoundError:
        return
    check_owned(st)  # A staged document may already carry its original mode.
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        unsafe()
    os.unlink(SCRATCH, dir_fd=db)


def replace(db, parent, name, raw, mode=0o600):
    clear_scratch(db)
    new_file(db, SCRATCH, raw)
    if mode != 0o600:
        with fd_at(db, SCRATCH, os.O_RDONLY) as fd:
            os.fchmod(fd, mode)
            os.fsync(fd)
    if db == parent:
        # Journal, events and blobs are immutable: a competing new entry wins.
        try:
            exclusive_rename(db, SCRATCH, parent, name)
        except FileExistsError:
            conflict()
    else:
        os.replace(SCRATCH, name, src_dir_fd=db, dst_dir_fd=parent)
    os.fsync(parent)
    if db != parent:
        os.fsync(db)


def blob(db, raw):
    if raw is None:
        return None
    key = digest(raw)
    name = 'blob-' + key
    old = private_read(db, name, len(raw), optional=True)
    if old is None:
        replace(db, db, name, raw)
    elif old != raw:
        unsafe()
    return key


def load_blob(db, key, kind):
    if key is None and kind == 'digest':
        return None
    if not isinstance(key, str) or not HASH.fullmatch(key):
        unsafe()
    raw = private_read(db, 'blob-' + key, FILES[kind][1])
    if digest(raw) != key:
        unsafe()
    return raw


def current(root, kind):
    name, limit = FILES[kind]
    return read_regular(root, name, limit, optional=kind == 'digest')


def read_event(db, name, identity, optional=False):
    raw = private_read(db, name, MAX_EVENT, optional)
    if raw is None:
        return None
    try:
        event = json.loads(raw)
        if not isinstance(event, dict) or event.pop('checksum', None) != digest(compact(event).encode()):
            unsafe()
        if (type(event['version']) is not int or event['version'] != 1 or event['store'] != identity or
                not EVENT.fullmatch(event['file']) or (name != JOURNAL and event['file'] != name) or
                event['kind'] not in ('record', 'approve', 'reject', 'undo') or
                not isinstance(event['files'], dict) or event['files'].keys() not in (set(), FILES.keys())):
            unsafe()
        for pair in event['files'].values():
            if not isinstance(pair, list) or len(pair) != 2:
                unsafe()
    except (TypeError, KeyError, ValueError, RecursionError):
        unsafe()
    return event


def swap(root, db, kind, raw):
    name, _ = FILES[kind]
    try:
        st = os.stat(name, dir_fd=root, follow_symlinks=False)
        check_owned(st)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not st.st_mode & stat.S_IWUSR:
            unsafe()
        mode = st.st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    if raw is None:
        os.unlink(name, dir_fd=root)
        os.fsync(root)
    else:
        replace(db, root, name, raw, mode)


def move(root, db, event, rollback):
    # Preflight *all* affected files before restoring any. Unexpected third values stay intact.
    actions = []
    for kind, pair in event['files'].items():
        before, after = (load_blob(db, key, kind) for key in pair)
        seen = current(root, kind)
        if seen != before and not (rollback and seen == after):
            conflict()
        wanted = before if rollback else after
        if seen != wanted:
            actions.append((kind, seen, wanted))
    for kind, expected, wanted in actions:
        if current(root, kind) != expected:
            conflict()
        swap(root, db, kind, wanted)


def recover(root, db, identity):
    if db is None:
        return False
    event = read_event(db, JOURNAL, identity, optional=True)
    if event is None:
        return False
    if event['kind'] not in ('approve', 'undo') or not event['files']:
        unsafe()
    if private_read(db, event['file'], MAX_EVENT, optional=True) is not None:
        unsafe()
    move(root, db, event, rollback=True)
    os.unlink(JOURNAL, dir_fd=db)
    os.fsync(db)
    return True


def event_names(db):
    if db is None:
        return []
    with os.scandir(db) as entries:
        return sorted(x.name for x in entries if EVENT.fullmatch(x.name))


def commit(root, db, identity, names, event, files):
    number = int(names[-1][6:-5])+1 if names else 1
    name = f'event-{number:016d}.json'
    pairs = {k: [blob(db, a), blob(db, b)] for k, (a, b) in files.items()}
    event.update(version=1, store=identity, file=name, files=pairs)
    event['checksum'] = digest(compact(event).encode())
    raw = compact(event).encode()
    if len(raw) > MAX_EVENT:
        raise StoreError('invalid_request', 'The proposal is too large to record.')
    if files:
        # Both complete images and all intended hashes are durable before the first rename.
        replace(db, db, JOURNAL, raw)
        move(root, db, event, rollback=False)
        try:
            exclusive_rename(db, JOURNAL, db, name)
        except FileExistsError:
            conflict()
        os.fsync(db)
    else:
        replace(db, db, name, raw)
