"""Proposal review, range accounting and audited undo under the canonical store lock."""
from contextlib import contextmanager, nullcontext
import json
import uuid

import essence_journal as journal
import essence_proposal as proposal
import essence_proposal_schema as schema
from essence_store import StoreError, open_store, require_native, unsafe


def conflict(message):
    raise StoreError('conflict', message)


def stream(source):
    return tuple(source[k] for k in schema.SOURCE_IDS[:3])


def interval(s):
    return (*stream(s), s['start'], s['end'])


def opaque():
    return uuid.uuid4().hex


class History:
    def __init__(self, db, identity):
        self.names = journal.event_names(db)
        self.proposals = {}
        self.latest = {}
        self.decisions = {}
        self.undone = set()
        self.last_writer = {}
        try:
            for name in self.names:
                event = journal.read_event(db, name, identity)
                journal.check_displaced(db, event)
                if event['kind'] == 'edit':
                    for target in event['files']:
                        self.last_writer[target] = event['transactionId']
                    continue  # manual portrait edits are not learned proposals
                pid, kind = event['proposalId'], event['kind']
                if kind == 'record':
                    selected = schema.selected(dict(source=event['source'], model=event['model'],
                        targets=[dict(documentId='portrait', sectionId=k) for k in event['targets']]))
                    schema.require(pid not in self.proposals and not event['files']
                                   and journal.HASH.fullmatch(event['snapshotId'])
                                   and journal.HASH.fullmatch(event['outputHash'])
                                   and event['requestHash'] == event['snapshotId'][:32])
                    schema.checked_edits(event['edits'], selected, event['requestHash'])
                    event['status'] = 'pending'
                    self.proposals[pid] = event
                    self.latest[interval(event['source'])] = event
                else:
                    record = self.proposals[pid]
                    schema.require(event['transactionId'] not in self.decisions)
                    for target in event['files']:
                        self.last_writer[target] = event['transactionId']
                    self.decisions[event['transactionId']] = event
                    if kind == 'undo':
                        parent = self.decisions[event['undoOf']]
                        schema.require(parent['kind'] == 'approve' and parent['proposalId'] == pid
                                       and parent['transactionId'] not in self.undone and event['files'])
                        self.undone.add(event['undoOf'])
                    else:
                        schema.require(record['status'] == 'pending' and
                                       bool(event['files']) == bool(kind == 'approve' and record['edits']))
                        record['status'] = 'approved' if kind == 'approve' else 'rejected'
        except (TypeError, KeyError, ValueError, schema.Invalid):
            unsafe()

    def match(self, source):
        record = self.latest.get(interval(source))
        if record is not None and record['source'] == source:
            return record['status'], record
        key = stream(source)
        boundaries = (source['firstId'], source['lastId'])
        for row in self.latest.values():
            other = row['source']
            if stream(other) == key and (
                    (source['start'] <= other['end'] and source['end'] >= other['start'])
                    or other['firstId'] in boundaries or other['lastId'] in boundaries):
                return 'overlap', None
        return 'unseen', None

    def lookup(self, table, key):
        schema.ident(key)
        item = table.get(key)
        if item is None:
            conflict('No matching record exists in this store.')
        return item


@contextmanager
def transaction(args, create=False):
    with proposal.errors(), open_store(args['path'], exclusive=True, allow_interrupted=True) as root:
        meta = require_native(root)
        with journal.state(root, create) as db:
            recovered = journal.recover(root, db, meta['storeId'])
            yield root, db, meta['storeId'], recovered


def recover(args):
    with transaction(args) as (_, _, _, recovered):
        return {'recovered': recovered}


def summary(r):
    return {k: r[k] for k in ('proposalId', 'status', 'source', 'model')}


def result(r):
    return {k: r[k] for k in ('proposalId', 'status')}


def changes(r, reverse=False):
    # Append-only grammar: the exact user-visible delta is a new bullet, not the whole section.
    return [{'documentId': e['documentId'], 'sectionId': e['sectionId'], 'reason': e['reason'],
             'before': '- '+e['append'] if reverse else '', 'after': '' if reverse else '- '+e['append']}
            for e in r['edits']]


def record(args):
    with proposal.errors():
        schema.fields(args, (*proposal.COMMON, 'snapshotId', 'output'), ('targets', 'retryRejected'))
        targets = schema.selected(args)
        schema.require(type(args.get('retryRejected', False)) is bool)
        raw = args['output']
        schema.require(isinstance(raw, str))
        output = schema.encoded(raw)
        schema.require(0 < len(output) <= schema.MAX_OUTPUT)
        output_hash = schema.digest(output)
    with transaction(args) as (root, db, identity, _):
        history = History(db, identity)
        status, existing = history.match(args['source'])
        if status == 'overlap':
            conflict('The source overlaps a recorded range.')
        if existing and not (status == 'rejected' and args.get('retryRejected')):
            if (existing['snapshotId'] != args['snapshotId'] or existing['model'] != args['model']
                    or existing['targets'] != list(targets) or existing['outputHash'] != output_hash):
                conflict('A different submission already exists for this source range.')
            return result(existing)
        snapshot, edits, _ = proposal.validated(root, args)
        event = dict(kind='record', proposalId=opaque(), model=args['model'], source=args['source'],
                     snapshotId=snapshot.id, requestHash=snapshot.request_hash, outputHash=output_hash,
                     targets=list(targets), edits=edits)
        with (nullcontext(db) if db is not None else journal.state(root, True)) as dest:
            journal.commit(root, dest, identity, history.names, event, {})
        return {'proposalId': event['proposalId'], 'status': 'pending'}


def status(args):
    with transaction(args) as (_, db, identity, _):
        schema.source(args['source'])
        status, r = History(db, identity).match(args['source'])
        return {'status': status, **({'proposalId': r['proposalId']} if r else {})}


def cursors(args):
    with transaction(args) as (_, db, identity, _):
        for field in schema.SOURCE_IDS[:3]:
            schema.ident(args[field])
        key = stream(args)
        items = {'accepted': [], 'rejected': [], 'pending': []}
        for row in History(db, identity).latest.values():
            if stream(row['source']) == key:
                items['accepted' if row['status'] == 'approved' else row['status']].append(row['source'])
        for sources in items.values():
            sources.sort(key=lambda s: s['start'])
        return items


def review(args):
    with transaction(args) as (_, db, identity, _):
        h = History(db, identity)
        r = h.lookup(h.proposals, args['proposalId'])
        return dict(summary(r), changes=changes(r))


def decide(args, kind):
    terminal = 'approved' if kind == 'approve' else 'rejected'
    with transaction(args) as (root, db, identity, _):
        h = History(db, identity)
        r = h.lookup(h.proposals, args['proposalId'])
        if r['status'] == terminal:
            return result(r)
        if r['status'] != 'pending':
            conflict('This proposal already has a different decision.')
        files = {}
        expected = {}
        if kind == 'approve':
            validate_args = dict(source=r['source'], model=r['model'], snapshotId=r['snapshotId'],
                                 output=json.dumps({'schemaVersion': 1, 'requestHash': r['requestHash'],
                                                    'edits': r['edits']}, ensure_ascii=False),
                                 targets=[{'documentId': 'portrait', 'sectionId': t} for t in r['targets']])
            snapshot, edits, after = proposal.validated(root, validate_args)
            expected = snapshot.identities
            if edits:
                stamp = (schema.digest(after)+'  portrait.md\n').encode()
                files = {'portrait': (snapshot.text.encode(), after), 'digest': (snapshot.stamp, stamp)}
        event = dict(kind=kind, transactionId=opaque(), proposalId=r['proposalId'])
        journal.commit(root, db, identity, h.names, event, files, expected)
        return {'proposalId': r['proposalId'], 'status': terminal}


def listing(args, audit):
    with transaction(args) as (_, db, identity, _):
        offset, limit = args.get('offset', 0), args.get('limit', 20)
        schema.require(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 50)
        schema.ident(args['profileId'])
        h = History(db, identity)
        rows = h.decisions.values() if audit else h.proposals.values()
        page, skipped = [], 0
        for row in reversed(rows):
            r = h.proposals[row['proposalId']]
            if r['source']['profileId'] != args['profileId']:
                continue
            if skipped < offset:
                skipped += 1
                continue
            if len(page) == limit:
                return {'items': page, 'nextOffset': offset+limit}
            item = summary(r)
            if audit:
                item.update(kind=row['kind'], transactionId=row['transactionId'])
            page.append(item)
        return {'items': page, 'nextOffset': None}


def undo(args, preview):
    with transaction(args) as (root, db, identity, _):
        h = History(db, identity)
        tx = h.lookup(h.decisions, args['transactionId'])
        if tx['kind'] != 'approve' or not tx['files'] or tx['transactionId'] in h.undone:
            conflict('This transaction has no changes available to undo.')
        if any(h.last_writer[k] != tx['transactionId'] for k in tx['files']):
            conflict('A later transaction touched these files. Its changes cannot be undone by this transaction.')
        expected = {k: images[1] for k, images in tx['images'].items()}
        journal.check_roots(root, expected)
        files = {}
        for kind, pair in tx['files'].items():
            before, after = (journal.load_blob(db, key, kind) for key in pair)
            files[kind] = (after, before)
        if preview:
            return {'transactionId': args['transactionId'], 'changes': changes(h.proposals[tx['proposalId']], True)}
        event = dict(kind='undo', transactionId=opaque(), proposalId=tx['proposalId'], undoOf=tx['transactionId'])
        journal.commit(root, db, identity, h.names, event, files, expected)
        return {k: event[k] for k in ('transactionId', 'undoOf')}


def operation(handler, required=(), optional=()):
    def checked(args):
        with proposal.errors():
            schema.fields(args, ('path', *required), optional)
            return handler(args)
    return checked


PAGE = ('offset', 'limit')
PID = ('proposalId',)
TID = ('transactionId',)
OPERATIONS = {
    'proposal.record': record,
    'proposal.status': operation(status, ('source',)),
    'proposal.cursors': operation(cursors, schema.SOURCE_IDS[:3]),
    'proposal.list': operation(lambda a: listing(a, False), ('profileId',), PAGE),
    'proposal.review': operation(review, PID),
    'proposal.approve': operation(lambda a: decide(a, 'approve'), PID),
    'proposal.reject': operation(lambda a: decide(a, 'reject'), PID),
    'proposal.recover': operation(recover),
    'history.list': operation(lambda a: listing(a, True), ('profileId',), PAGE),
    'history.previewUndo': operation(lambda a: undo(a, True), TID),
    'history.undo': operation(lambda a: undo(a, False), TID),
}
CAPABILITIES = {'proposal': 1, 'history': 1}
