"""Journal, review and range behavior across independent native invocations."""
import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_native_proposals as protocol


class Changes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'store'
        self.doc = self.root / 'portrait.md'
        self.stamp = self.root / 'portrait.md.sha256'
        self.ok('store.create', scope='personal')
        self.original = self.doc.read_bytes()
        self.key = dict(profileId='demo', sessionId='one', branchId='main')

    def call(self, op, **args):
        return protocol.call(op, dict(path=str(self.root), **args))

    def ok(self, op, **args):
        reply = self.call(op, **args)
        self.assertTrue(reply['ok'], reply)
        return reply['result']

    def stage_args(self, start, end=None, profile='demo', empty=False):
        end = start if end is None else end
        source = dict(self.key, profileId=profile, start=start, end=end, firstId=f'm{start}', lastId=f'm{end}')
        model = dict(provider='fixture', id='example')
        prepared = self.ok('proposal.prepare', source=source, model=model,
                           messages=[dict(role='user', text='Short notes please.')])
        prompt = json.loads(prepared['prompt'])
        edit = dict(protocol.WIRE['modelOutput']['edits'][0], baseHash=prompt['targets'][0]['baseHash'])
        return dict(source=source, model=model, snapshotId=prepared['snapshotId'],
                    output=json.dumps({'schemaVersion': 1, 'requestHash': prompt['requestHash'],
                                       'edits': [] if empty else [edit]}))

    def record(self, **args):
        return self.ok('proposal.record', **args)['proposalId']

    def history(self):
        return self.ok('history.list', profileId='demo')['items']

    def test_review_approve_history_audited_undo(self):
        self.doc.chmod(0o640)
        args = self.stage_args(4)
        pid = self.record(**args)
        self.assertEqual(self.original, self.doc.read_bytes())
        self.assertEqual(self.record(**args), pid)
        self.assertEqual(self.ok('proposal.list', profileId='demo')['items'][0]['status'], 'pending')
        change, = self.ok('proposal.review', proposalId=pid)['changes']
        self.assertEqual(change, protocol.WIRE['reviewDeltaExample'])
        self.ok('proposal.approve', proposalId=pid)
        data = self.doc.read_bytes()
        self.assertEqual(self.stamp.read_text(), hashlib.sha256(data).hexdigest()+'  portrait.md\n')
        self.assertIn(change['after'].encode(), data.split(b'### 2. COMMUNICATION')[1].split(b'### 3.')[0])
        self.assertEqual(self.record(**args), pid)
        self.ok('proposal.approve', proposalId=pid)
        tx, = self.history()
        self.assertEqual(tx['kind'], 'approve')
        tid = tx['transactionId']
        self.assertEqual(self.ok('history.previewUndo', transactionId=tid)['changes'][0]['before'], change['after'])
        undone = self.ok('history.undo', transactionId=tid)
        self.assertNotEqual(undone['transactionId'], tid)
        self.assertEqual([t['kind'] for t in self.history()], ['undo', 'approve'])
        self.assertEqual(self.original, self.doc.read_bytes())
        self.assertEqual(self.doc.stat().st_mode & 0o777, 0o640)
        self.assertFalse(self.stamp.exists())
        self.assertEqual(self.ok('proposal.cursors', **self.key)['accepted'], [args['source']])
        self.assertEqual(self.call('history.undo', transactionId=tid)['error']['code'], 'conflict')
        for path in (self.root/'.essence-state').iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_range_replay_cannot_substitute_a_different_pending_submission(self):
        args = self.stage_args(1)
        pid = self.record(**args)
        empty = json.loads(args['output'])
        empty['edits'] = []
        for change in (dict(output=json.dumps(empty)), dict(model=dict(provider='fixture', id='other'))):
            reply = self.call('proposal.record', **dict(args, **change))
            self.assertEqual(reply['error']['code'], 'conflict')
        self.assertEqual(self.ok('proposal.review', proposalId=pid)['changes'], [protocol.WIRE['reviewDeltaExample']])

    def test_rejected_gaps_explicit_retry_and_approved_empty(self):
        first = self.stage_args(2, 4)
        pid = self.record(**first)
        self.ok('proposal.reject', proposalId=pid)
        self.assertEqual(self.ok('proposal.record', **first)['status'], 'rejected')
        overlap = self.stage_args(4, 6)
        self.assertEqual(self.ok('proposal.status', source=overlap['source'])['status'], 'overlap')
        self.assertEqual(self.call('proposal.record', **overlap)['error']['code'], 'conflict')
        moved = dict(first['source'], firstId='forged')
        self.assertEqual(self.ok('proposal.status', source=moved)['status'], 'overlap')
        shifted = dict(first['source'], start=30, end=32)
        self.assertEqual(self.ok('proposal.status', source=shifted)['status'], 'overlap')
        later = self.stage_args(10, 10, empty=True)
        self.ok('proposal.approve', proposalId=self.record(**later))
        self.assertEqual(self.ok('proposal.cursors', **self.key),
                         {'accepted':[later['source']], 'pending':[], 'rejected':[first['source']]})
        self.assertEqual(self.original, self.doc.read_bytes())
        self.assertFalse(self.stamp.exists())
        retry = self.record(**first, retryRejected=True)
        self.assertNotEqual(pid, retry)
        self.assertEqual(self.ok('proposal.review', proposalId=pid)['status'], 'rejected')
        other = self.stage_args(2, 4, profile='other')
        self.record(**other)
        self.assertEqual(self.ok('proposal.cursors', **dict(self.key, profileId='other'))['pending'], [other['source']])

    def test_concurrent_writers_one_wins_undo_refuses_later_user_edit(self):
        args = [self.stage_args(i) for i in (1, 2)]
        ids = [self.record(**a) for a in args]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda pid: self.call('proposal.approve', proposalId=pid), ids))
        self.assertEqual(sum(r['ok'] for r in replies), 1, replies)
        self.assertEqual(next(r for r in replies if not r['ok'])['error']['code'], 'conflict')
        winner = next(i for i, r in enumerate(replies) if r['ok'])
        self.assertEqual(self.ok('proposal.cursors', **self.key)['accepted'], [args[winner]['source']])
        self.assertEqual(self.call('proposal.approve', proposalId=ids[1-winner])['error']['code'], 'conflict')
        self.doc.write_bytes(self.doc.read_bytes()+b'Manually edited.\n')
        tid = self.history()[0]['transactionId']
        self.assertEqual(self.call('history.undo', transactionId=tid)['error']['code'], 'conflict')
        self.assertTrue(self.doc.read_bytes().endswith(b'Manually edited.\n'))
        self.assertEqual(len(self.history()), 1)

    def crash(self, op, args, point):
        # Inject termination inside a separate process. No crash switch in shipped code.
        program = '''import os,sys,json,runpy
sys.path.insert(0,sys.argv[1]); import essence_journal as journal
if sys.argv[2] == 'before':
    journal.move = lambda *a, **kw: os._exit(42)
else:
    swap = journal.swap
    def stop(*args):
        swap(*args); os._exit(42)
    journal.swap = stop
runpy.run_path(sys.argv[3],run_name='__main__')'''
        request = {'v':1, 'id':'crash', 'op':op, 'args':dict(path=str(self.root), **args)}
        proc = subprocess.run([sys.executable, '-IBS', '-c', program, str(protocol.ENTRY.parent), point, str(protocol.ENTRY)],
                              input=json.dumps(request), capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 42, proc.stderr)

    def test_interrupted_apply_restored_before_history_or_cursor_exposure(self):
        args = self.stage_args(1)
        pid = self.record(**args)
        for point in ('before','after'):
            self.crash('proposal.approve', {'proposalId':pid}, point)
            self.assertEqual(self.call('store.inspect')['error']['code'], 'conflict')
            self.assertEqual(self.ok('proposal.cursors', **self.key), {'accepted':[], 'pending':[args['source']], 'rejected':[]})
            self.assertEqual(self.original, self.doc.read_bytes())
            self.assertFalse(self.stamp.exists())
            self.assertEqual(self.history(), [])
            self.assertFalse(self.ok('proposal.recover')['recovered'])
        self.ok('proposal.approve', proposalId=pid)
        applied, stamp = self.doc.read_bytes(), self.stamp.read_bytes()
        tid = self.history()[0]['transactionId']
        self.crash('history.undo', {'transactionId':tid}, 'after')
        self.assertTrue(self.ok('proposal.recover')['recovered'])
        self.assertEqual((self.doc.read_bytes(), self.stamp.read_bytes()), (applied,stamp))
        self.assertEqual([t['kind'] for t in self.history()], ['approve'])

    def test_recovery_refuses_unknown_user_bytes(self):
        pid = self.record(**self.stage_args(1))
        self.crash('proposal.approve', {'proposalId':pid}, 'after')
        self.doc.write_bytes(b'Owner edited during interruption.\n')
        self.assertEqual(self.call('proposal.recover')['error']['code'], 'conflict')
        self.assertEqual(self.doc.read_bytes(), b'Owner edited during interruption.\n')
        self.assertEqual(self.call('store.inspect')['error']['code'], 'conflict')

    def test_invalid_stage_leaves_no_pending_state_or_cursor(self):
        args = self.stage_args(1)
        args['output'] = '{"schemaVersion":1,"edits":"invalid"}'
        self.assertEqual(self.call('proposal.record', **args)['error']['code'], 'invalid_request')
        self.assertEqual(self.ok('proposal.status', source=args['source']), {'status':'unseen'})
        self.assertFalse((self.root/'.essence-state').exists())

    def test_corrupt_journal_cannot_restore_different_images(self):
        pid = self.record(**self.stage_args(1))
        self.crash('proposal.approve', {'proposalId':pid}, 'after')
        path = self.root/'.essence-state/pending.json'
        event = json.loads(path.read_bytes())
        event['files']['portrait'].reverse()
        path.write_text(json.dumps(event))
        seen = self.doc.read_bytes()
        self.assertEqual(self.call('proposal.recover')['error']['code'], 'unsafe_store')
        self.assertEqual(self.doc.read_bytes(), seen)

    def test_private_state_does_not_hide_unsafe_links_from_inspection(self):
        self.record(**self.stage_args(1))
        state = self.root/'.essence-state'
        (state/'not-a-document').symlink_to(self.doc)
        self.assertEqual(self.call('store.inspect')['error']['code'], 'unsafe_store')
