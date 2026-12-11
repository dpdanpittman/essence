"""Read-only synthesis preparation and validation on a native store snapshot."""
import os
from contextlib import contextmanager

from essence_platform import policy_hash
from essence_store import StoreError, fd_at, open_store, private_file, require_native, unsafe
import essence_proposal_schema as schema

COMMON = ('path', 'source', 'model')
DIGEST = 'portrait.md.sha256'
DOCUMENT = 'portrait.md'


@contextmanager
def errors():
    try:
        yield
    except schema.Invalid:
        raise StoreError('invalid_request', 'Invalid synthesis request or proposal.') from None
    except schema.InvalidPortrait:
        raise StoreError('unsafe_store', 'The portrait has an unsupported structure.') from None


def image(parent, name, limit):
    """Read bytes and identity on one pinned descriptor; absence is an explicit precondition."""
    try:
        with fd_at(parent, name, os.O_RDONLY) as fd:
            st = private_file(fd, limit)
            with os.fdopen(fd, 'rb', closefd=False) as f:
                data = f.read(limit+1)
            if len(data) > limit:
                unsafe()
            policy = policy_hash(fd)
            if os.fstat(fd).st_ctime_ns != st.st_ctime_ns or len(data) != st.st_size:
                raise StoreError('conflict', 'The file changed while it was being read.')
            return data, [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_mode,
                          st.st_uid, st.st_gid, schema.digest(data), policy]
    except FileNotFoundError:
        return None, None


def base(fd, args, targets):
    meta = require_native(fd)
    raw, portrait_id = image(fd, DOCUMENT, schema.MAX_PORTRAIT)
    if raw is None:
        unsafe()
    stamp, digest_id = image(fd, DIGEST, 256)
    st = os.fstat(fd)
    snapshot = schema.Snapshot(raw, [meta['storeId'], st.st_dev, st.st_ino], args, targets)
    snapshot.identities = {'portrait': portrait_id, 'digest': digest_id}
    snapshot.stamp = stamp
    if stamp is not None and stamp.rstrip(b'\n') not in (
            snapshot.base.encode(), (snapshot.base + '  portrait.md').encode(),
            (snapshot.base + ' *portrait.md').encode()):
        raise StoreError('conflict', 'The portrait does not match its recorded digest.')
    return snapshot


def validated(fd, args):
    snapshot = base(fd, args, schema.selected(args))
    token = args['snapshotId']
    schema.require(isinstance(token, str) and len(token) == 64 and all(c in '0123456789abcdef' for c in token))
    snapshot.bind(token[:32])
    if snapshot.id != args['snapshotId']:
        raise StoreError('conflict', 'The proposal no longer matches its source or store snapshot.')
    edits = schema.parse_output(args['output'], snapshot)
    return snapshot, edits, snapshot.render(edits)


def prepare(args):
    with errors():
        schema.fields(args, (*COMMON, 'messages'), ('targets',))
        schema.check_messages(args['messages'])
        targets = schema.selected(args)
        with open_store(args['path'], exclusive=False) as fd:
            return base(fd, args, targets).payload(args['messages'])


def validate(args):
    with errors():
        schema.fields(args, (*COMMON, 'snapshotId', 'output'), ('targets',))
        with open_store(args['path'], exclusive=False) as fd:
            _, edits, _ = validated(fd, args)
            return {'edits': edits}


OPERATIONS = {'proposal.prepare': prepare, 'proposal.validate': validate}
CAPABILITIES = {'synthesis': 1}
