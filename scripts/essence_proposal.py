"""Read-only synthesis preparation and validation on a native store snapshot."""
import os
from contextlib import contextmanager

from essence_store import StoreError, open_store, read_at, require_native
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


def read_regular(parent, name, limit, optional=False):
    """name comes from the engine, never the caller. Pin and inspect before reading."""
    try:
        return read_at(parent, name, limit)
    except FileNotFoundError:
        if optional:
            return None
        raise StoreError('unsafe_store', 'A required store file is missing.') from None


def base(fd, args, targets):
    meta = require_native(fd)
    raw = read_regular(fd, DOCUMENT, schema.MAX_PORTRAIT)
    stamp = read_regular(fd, DIGEST, 256, optional=True)
    st = os.fstat(fd)
    snapshot = schema.Snapshot(raw, [meta['storeId'], st.st_dev, st.st_ino], args, targets)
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
