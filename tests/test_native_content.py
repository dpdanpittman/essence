import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class NativeContent(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.store = self.home / 'store'
        self.ok('store.create', scope='work')

    def request(self, op, **args):
        args['path'] = str(self.store)
        p = subprocess.run([sys.executable, '-I', ROOT / 'scripts/essence-protocol.py'],
                           cwd=self.home, env={'HOME': str(self.home)}, text=True, capture_output=True,
                           input=json.dumps({'v': 1, 'id': 'content', 'op': op, 'args': args}), timeout=5)
        self.assertEqual((p.returncode, p.stderr), (0, ''))
        return json.loads(p.stdout)

    def ok(self, op, **args):
        r = self.request(op, **args)
        self.assertTrue(r['ok'], r)
        return r['result']

    def landscape(self, slug, trigger):
        return self.ok('browse.create', kind='landscape', slug=slug, title=slug.title(), triggers=[trigger])

    def test_only_relevant_landscapes_reach_context_and_triggers_can_change(self):
        one = self.landscape('orchard', 'apple')
        self.landscape('plumbing', 'pipe')
        def select(query):
            return self.ok('context.select', event='input', query=query)['items']
        self.assertEqual([x['id'] for x in select('An APPLE')], [one['id']])
        self.ok('browse.triggers', id=one['id'], baseHash=one['baseHash'], triggers=['pear'])
        self.assertEqual(select('An apple'), [])
        self.assertIn('Triggers: pear', select('A pear')[0]['text'])
        r = self.ok('context.select', event='compact', budgetBytes=32, actionLandscape=one['id'])
        self.assertEqual([x['id'] for x in r['items']], ['portrait', one['id']])
        self.assertTrue(all(x['omitted'] for x in r['items']))
        identity = self.ok('context.select', event='start')['items'][0]
        self.assertIn('### 1.', identity['text'])
        self.assertNotIn('### 2.', identity['text'])
        self.assertTrue(identity['omitted'])
        self.assertLessEqual(sum(len(x['text'].encode()) for x in r['items']), 32)

    def test_stale_manual_edit_preserves_newer_text(self):
        row = self.landscape('orchard', 'pear')
        page = self.ok('browse.read', id=row['id'])
        self.ok('browse.edit', id=row['id'], baseHash=page['baseHash'], text='# Orchard\nLatest\n')
        old = self.request('browse.edit', id=row['id'], baseHash=page['baseHash'], text='# Orchard\nStale\n')
        self.assertEqual(old['error']['code'], 'conflict')
        self.assertEqual(self.ok('browse.read', id=row['id'])['text'], '# Orchard\nLatest\n')

    def test_month_pages_preserve_split_multibyte_character(self):
        saved = 'z' * (16384 - 2) + '𐐀 final note\n'
        (self.store / 'sketchbook/2026-12.md').write_text(saved)
        first = self.ok('browse.read', id='month:2026-12')
        last = self.ok('browse.read', id='month:2026-12', cursor=first['nextCursor'])
        self.assertEqual(saved, first['text'] + last['text'])
        self.assertIsNone(last['nextCursor'])
        self.assertEqual(first['baseHash'], hashlib.sha256(saved.encode()).hexdigest())
        self.assertEqual(self.ok('browse.list', kind='month')['items'][0]['id'], 'month:2026-12')

    def test_search_month_only_emits_matches_and_resumes_long_unicode_lines(self):
        hit = 'Local Pear ' + '𐐀' * 4500 + '\n'
        (self.store / 'sketchbook/2026-12.md').write_text('omit me\n' + hit + 'skip\nDry PEAR\n')
        first = self.ok('browse.read', id='month:2026-12', query='pear')
        rest = self.ok('browse.read', id='month:2026-12', query='pear', cursor=first['nextCursor'])
        self.assertEqual(first['text'] + rest['text'], hit + 'Dry PEAR\n')
        self.assertIsNone(rest['nextCursor'])

    def test_landscape_returns_only_existing_local_links_and_current_triggers(self):
        row = self.landscape('orchard', 'pear')
        self.ok('browse.create', kind='brush', slug='account', title='Account')
        self.ok('browse.create', kind='brush', slug='remote', title='Remote')
        doc = ('# Orchard\nTriggers: pear\n(brushes/account.md) (strokes/missing.md) '
               '(../brushes/bad.md) https://example.test/?path=brushes/remote.md\n')
        self.ok('browse.edit', id=row['id'], baseHash=row['baseHash'], text=doc)
        page = self.ok('browse.read', id=row['id'])
        self.assertEqual(page['links'], ['brush:account'])
        self.assertEqual(page['triggers'], ['pear'])

    def test_malformed_or_commented_portrait_never_expands_context(self):
        root = self.store / 'portrait.md'
        valid = root.read_text()
        root.write_text(valid.replace('### 2. COMMUNICATION', '###2. COMMUNICATION\nMust stay private'))
        self.assertEqual(self.ok('context.select', event='resume')['items'][0]['text'], '')
        self.landscape('secret', 'other')
        (self.store / 'landscapes/secret.md').write_text('# Secret\n')
        example = '- **secret** (landscapes/secret.md). Triggers: dangerous.'
        root.write_text(valid.replace('### 1. IDENTITY', '### 1. IDENTITY\nMention ### 11.\n' + example)
                        + '\n<!--\n' + example + '\n-->\n```\n' + example + '\n```\n')
        self.assertEqual(self.ok('context.select', event='input', query='dangerous')['items'], [])

    def test_full_trigger_line_governs_disclosure(self):
        row = self.landscape('pear', 'apple')
        with (self.store / 'portrait.md').open('a') as f:
            f.write('\n- **pear** (landscapes/pear.md). Triggers: apple.\n')
        document = (self.store / 'landscapes/pear.md')
        document.write_text('x' * (8192 - 15) + '\nTriggers: blueberry\nPrivate text')
        for query in ('apple', 'blueb'):
            self.assertEqual(self.ok('context.select', event='input', query=query)['items'], [])
        self.assertEqual(self.ok('context.select', event='input', query='blueberry')['items'][0]['id'], row['id'])

    def test_portrait_save_refuses_unsupported_shape_and_readonly_digest_before_mutating(self):
        page = self.ok('browse.read', id='portrait')
        bad = self.request('browse.edit', id='portrait', baseHash=page['baseHash'],
                           text=page['text'].replace('### 1. IDENTITY', '### 1. PRIVATE'))
        self.assertEqual(bad['error']['code'], 'invalid_request')
        stamp = self.store / 'portrait.md.sha256'
        stamp.write_text(page['baseHash'] + '  portrait.md\n')
        stamp.chmod(0o400)
        refused = self.request('browse.edit', id='portrait', baseHash=page['baseHash'], text=page['text'] + '\n')
        self.assertFalse(refused['ok'])
        self.assertEqual(self.ok('browse.read', id='portrait')['baseHash'], page['baseHash'])

    def test_read_and_edit_never_follow_a_store_document_symlink(self):
        target = self.home / 'not-a-landscape'
        target.write_text('Private data outside this store')
        (self.store / 'landscapes/link.md').symlink_to(target)
        r = self.request('browse.read', id='landscape:link')
        self.assertEqual(r['error']['code'], 'unsafe_store')
        self.assertNotIn('Private data', str(r))
        self.assertEqual(self.request('browse.read', id='landscape:../../elsewhere')['error']['code'], 'invalid_request')

    def test_manual_portrait_edit_commits_digest_and_does_not_fabricate_a_proposal(self):
        page = self.ok('browse.read', id='portrait')
        new = page['text'].replace('### 1. IDENTITY\n', '### 1. IDENTITY\n\nI am Juniper.\n')
        row = self.ok('browse.edit', id='portrait', baseHash=page['baseHash'], text=new)
        self.assertEqual((self.store / 'portrait.md.sha256').read_text(), row['baseHash'] + '  portrait.md\n')
        self.assertIn('I am Juniper.', self.ok('context.select', event='resume')['items'][0]['text'])
        self.assertEqual(self.ok('proposal.list', profileId='work')['items'], [])
        stale = self.request('browse.edit', id='portrait', baseHash=page['baseHash'], text=page['text'])
        self.assertEqual(stale['error']['code'], 'conflict')
