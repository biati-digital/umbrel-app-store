import base64, json, pathlib, re, tempfile, time, unittest, uuid
from unittest.mock import patch
from scheduler import Mail, Missing, Store, Problem, clean, digest, envelope, parse, stored_difference
from fake_mail import FakeMail, FakeServer

RAW = (b'From: Me <me@example.com>\nTo: to@example.com\nCc: cc@example.com\nSubject: Hello\n'
       b'Message-ID: <abc@example.com>\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=X\n\n'
       b'--X\nContent-Type: text/html\n\n<p>Hi <b>there</b></p>\n--X\nContent-Type: application/pdf\n'
       b'Content-Disposition: attachment; filename=a.pdf\nContent-Transfer-Encoding: base64\n\nJVBERi0=\n--X--\n')
ACCOUNT = {'id': 'a', 'paused': False, 'email': 'me@example.com', 'aliases': [], 'sent': 'Sent', 'drafts': 'Drafts', 'name': 'Me'}


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); p = pathlib.Path(self.tmp.name)
        self.s = Store(p / 'data', p / 'secrets')
        self.s.db.execute("INSERT INTO accounts VALUES('a',?,X'00',0)", (json.dumps({k: ACCOUNT[k] for k in ('email', 'aliases', 'name', 'sent', 'drafts')}),))
        self.s.account = lambda id: dict(ACCOUNT)
        self.server = FakeServer()
        self.patch = patch('scheduler.Mail', side_effect=self.server.mail); self.patch.start()

    def tearDown(self):
        self.patch.stop(); self.s.db.close(); self.s.lockfile.close(); self.tmp.cleanup()

    def request(self, raw=RAW, session=None, due=None, bcc=('hidden@example.com',), sender='me@example.com'):
        return {'session': session or str(uuid.uuid4()), 'due': due or int(time.time()) + 3600, 'from': sender,
                'bcc': list(bcc), 'raw': base64.b64encode(raw).decode()}

    def test_pairing(self):
        token = self.s.pair('Mac')
        self.assertTrue(token.startswith('sch_'))
        self.assertIsNotNone(self.s.device(token))
        self.assertIsNone(self.s.device(token + 'x'))
        self.assertNotIn(token, json.dumps(self.s.rows('SELECT * FROM devices')))
        self.s.revoke(self.s.devices()[0]['id'])
        self.assertIsNone(self.s.device(token))

    def test_ingest_stores_complete_message_with_bcc(self):
        receipt = self.s.ingest(self.request())
        self.assertEqual(receipt['source_sha256'], digest(RAW))
        (uid, stored), = self.server.boxes['Scheduled'].items()
        self.assertIn(b'<p>Hi <b>there</b></p>', stored)
        self.assertIn(b'filename=a.pdf', stored)
        self.assertIn(b'\r\nBcc: hidden@example.com\r\n', stored)
        self.assertNotIn(b'\n\n', stored.replace(b'\r\n', b''))
        _, recipients = envelope(stored, ACCOUNT)
        self.assertEqual(recipients, ['to@example.com', 'cc@example.com', 'hidden@example.com'])
        self.assertNotIn(b'Bcc', clean(stored))
        self.assertEqual(self.server.boxes['Sent'], {})
        job = self.s.device_job(receipt['id'])
        self.assertEqual((job['status'], job['stored']), ('scheduled', True))

    def test_retry_is_idempotent(self):
        req = self.request()
        first = self.s.ingest(req); second = self.s.ingest(req)
        self.assertEqual(first, second)
        self.assertEqual(len(self.server.boxes['Scheduled']), 1)

    def test_same_message_other_window_rejected(self):
        self.s.ingest(self.request())
        with self.assertRaisesRegex(Problem, 'already scheduled'):
            self.s.ingest(self.request())
        self.assertEqual(len(self.server.boxes['Scheduled']), 1)

    def test_already_sent_rejected(self):
        self.server.boxes['Sent'][99] = RAW.replace(b'\n', b'\r\n')
        with self.assertRaisesRegex(Problem, 'already in Sent'):
            self.s.ingest(self.request())
        self.assertNotIn('Scheduled', self.server.boxes)
        self.assertEqual(self.s.rows('SELECT * FROM jobs'), [])

    def test_unknown_sender_and_past_due(self):
        with self.assertRaisesRegex(Problem, 'not an account'):
            self.s.ingest(self.request(sender='other@example.com'))
        with self.assertRaisesRegex(Problem, 'future'):
            self.s.ingest(self.request(due=int(time.time()) + 5))

    def test_cancel_frees_message_for_reschedule(self):
        receipt = self.s.ingest(self.request())
        self.s.discard(receipt['id'])
        self.assertEqual(self.server.boxes['Scheduled'], {})
        self.assertEqual(self.s.one('SELECT status FROM jobs WHERE id=?', (receipt['id'],))['status'], 'cancelled')
        again = self.s.ingest(self.request())
        self.assertNotEqual(again['id'], receipt['id'])

    def test_leftover_draft_blocks_delivery(self):
        receipt = self.s.ingest(self.request())
        self.server.boxes['Drafts'][50] = RAW.replace(b'\n', b'\r\n')
        self.s.db.execute("UPDATE settings SET v=0 WHERE k='suspended'"); self.s.db.execute("UPDATE settings SET v=1 WHERE k='live'")
        self.s.db.execute('UPDATE jobs SET due=? WHERE id=?', (int(time.time()) - 1, receipt['id']))
        with patch('scheduler.deliver') as deliver:
            self.s.tick(); deliver.assert_not_called()
        self.assertEqual(self.s.one('SELECT status FROM jobs WHERE id=?', (receipt['id'],))['status'], 'attention')

    def test_delivery_after_handoff(self):
        receipt = self.s.ingest(self.request())
        self.s.db.execute("UPDATE settings SET v=0 WHERE k='suspended'"); self.s.db.execute("UPDATE settings SET v=1 WHERE k='live'")
        self.s.db.execute('UPDATE jobs SET due=? WHERE id=?', (int(time.time()) - 1, receipt['id']))
        with patch('scheduler.deliver') as deliver:
            self.s.tick()
            payload = deliver.call_args[0][1]
        self.assertEqual(envelope(payload, ACCOUNT)[1], ['to@example.com', 'cc@example.com', 'hidden@example.com'])
        self.assertEqual(self.s.one('SELECT status FROM jobs WHERE id=?', (receipt['id'],))['status'], 'sent')
        (_, sent), = self.server.boxes['Sent'].items()
        self.assertIn(b'Bcc: hidden@example.com', sent)
        self.assertNotIn(b'X-Umbrel', sent)
        self.assertEqual(self.server.boxes['Scheduled'], {})

    def test_retry_recovers_incomplete_handoff(self):
        req = self.request()
        with patch.object(FakeMail, 'scheduled', side_effect=Missing('No longer in Scheduled')):
            with self.assertRaises(Missing): self.s.ingest(req)
        stray = self.s.one('SELECT * FROM jobs')
        self.assertEqual(stray['status'], 'attention')
        receipt = self.s.ingest(req)
        self.assertEqual(len(self.server.boxes['Scheduled']), 1)
        self.assertEqual(self.s.device_job(receipt['id'])['stored'], True)
        old = self.s.one('SELECT status, client_key FROM jobs WHERE id=?', (stray['id'],))
        self.assertEqual((old['status'], old['client_key']), ('cancelled', None))

    def test_other_attention_still_blocks_retry(self):
        req = self.request()
        receipt = self.s.ingest(req)
        self.s.status(receipt['id'], 'attention', 'Delivery interrupted')
        with self.assertRaises(Problem): self.s.ingest(req)

    def test_provider_rewrite_accepted_when_equivalent(self):
        def rewrite(raw):
            raw = raw.replace(b'Subject: Hello\r\n', b'Subject:\r\n Hello\r\nX-Zoho-Virus-Status: 1\r\n')
            return raw.replace(b'Content-Type: text/html\r\n\r\n<p>Hi <b>there</b></p>',
                               b'Content-Type: text/html\r\nContent-Transfer-Encoding: base64\r\n\r\n' + base64.b64encode(b'<p>Hi <b>there</b></p>'))
        self.server.rewrite = rewrite
        receipt = self.s.ingest(self.request())
        (_, stored), = self.server.boxes['Scheduled'].items()
        self.assertIn(b'X-Zoho-Virus-Status', stored)
        job = self.s.one('SELECT hash, status FROM jobs WHERE id=?', (receipt['id'],))
        self.assertEqual((job['hash'], job['status']), (digest(stored), 'scheduled'))

    def test_provider_rewrite_rejected_when_content_differs(self):
        self.server.rewrite = lambda raw: raw.replace(b'To: to@example.com', b'To: other@example.com')
        with self.assertRaisesRegex(Problem, 'header to'): self.s.ingest(self.request())
        self.server.rewrite = lambda raw: raw.replace(b'JVBERi0=', b'JVBERi4w')
        with self.assertRaisesRegex(Problem, r'part 2 \(application/pdf\) content'): self.s.ingest(self.request(RAW.replace(b'<abc@', b'<def@')))

    def test_stored_difference_ignores_line_endings_in_text(self):
        ours = b'From: a@x.com\r\nContent-Type: text/plain\r\n\r\nline 1  \r\nline 2\r\n'
        self.assertIsNone(stored_difference(ours, ours.replace(b'1  \r\n', b'1\n')))
        self.assertEqual(stored_difference(ours, ours.replace(b'line 2', b'line 3')), 'part 1 (text/plain) content')
        self.assertEqual(stored_difference(ours, ours.replace(b'\r\n\r\n', b'\r\nBcc: z@x.com\r\n\r\n')), 'header bcc')


class HeaderBlindIMAP:
    """Mimics Zoho: UID SEARCH HEADER never matches, everything else works."""

    def __init__(self, messages):
        self.messages = messages

    def select(self, box, readonly=False):
        return 'OK', [b'1']

    def response(self, code):
        return code, [b'7']

    def uid(self, command, *args):
        if command == 'SEARCH':
            return 'OK', [b'' if 'HEADER' in args else b' '.join(str(u).encode() for u in self.messages)]
        uids, spec = args
        fields = re.search(r'HEADER\.FIELDS \(([^)]*)\)', spec)
        out = []
        for uid in uids.split(','):
            raw = self.messages[int(uid)]
            if fields:
                name = fields.group(1)
                body = f'{name}: {parse(raw).get(name)}\r\n\r\n'.encode() if parse(raw).get(name) else b'\r\n'
                out += [(f'{uid} (UID {uid} BODY[HEADER.FIELDS ({name})] {{{len(body)}}}'.encode(), body), b')']
            else:
                out += [(f'{uid} (UID {uid} FLAGS (\\Seen) BODY[] {{{len(raw)}}}'.encode(), raw), b')']
        return 'OK', out


class HeaderSearchFallbackTests(unittest.TestCase):
    def mail(self, messages):
        m = Mail({}); m.c = HeaderBlindIMAP(messages)
        return m

    def test_scheduled_found_without_header_search(self):
        mine = b'X-Umbrel-Scheduled-ID: s1\r\nSubject: a\r\n\r\nbody'
        other = b'X-Umbrel-Scheduled-ID: s2\r\nSubject: b\r\n\r\nbody'
        self.assertEqual(self.mail({3: other, 9: mine}).scheduled('s1'), (9, mine))
        with self.assertRaises(Missing): self.mail({3: other}).scheduled('s1')

    def test_sent_guard_found_without_header_search(self):
        raw = b'Message-ID: <abc@example.com>\r\nSubject: a\r\n\r\nbody'
        self.assertEqual(self.mail({4: raw}).find('Sent', 'Message-ID', '<abc@example.com>', since=0), [(4, raw)])
        self.assertEqual(self.mail({4: raw}).find('Sent', 'Message-ID', '<zzz@example.com>', since=0), [])


if __name__ == '__main__':
    unittest.main()
