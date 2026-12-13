import json, pathlib, tempfile, time, unittest
from unittest.mock import patch
from scheduler import Mail, Store, SafeRetry, Uncertain, Problem, digest, parse, envelope
from fake_mail import FakeServer

ACCOUNT = {'id': 'a', 'paused': False, 'email': 'me@example.com', 'aliases': [], 'sent': 'Sent', 'drafts': 'Drafts', 'name': 'Me'}


def draft(due_ms, mid=b'<d1@example.com>', subject=b'Later'):
    return (b'From: Me <me@example.com>\r\nTo: to@example.com\r\nBcc: hidden@example.com\r\nSubject: ' + subject +
            b'\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\nMessage-ID: ' + mid +
            b'\r\nX-Macos-Native-Send-At: ' + str(due_ms).encode() + b'\r\nX-Mozilla-Draft-Info: internal/draft; vcard=0\r\n'
            b'X-Identity-Key: id1\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\nHello\r\n')


class DraftTests(unittest.TestCase):
    def test_mailbox_scan_streams_message_bodies(self):
        mail = Mail.__new__(Mail)
        reads = []
        mail.select = lambda box: 1
        mail.search = lambda *args: [b'1', b'2']
        mail.header_values = lambda ids, header: [(b'1', 'first'), (b'2', 'second')]
        mail.fetch_in = lambda box, uid: reads.append(uid) or b'message'
        messages = mail.with_header('Drafts', 'X-Macos-Native-Send-At')
        self.assertEqual(reads, [])
        self.assertEqual(next(messages), (1, 'first', b'message'))
        self.assertEqual(reads, [b'1'])
        self.assertEqual(next(messages), (2, 'second', b'message'))
        self.assertEqual(reads, [b'1', b'2'])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); p = pathlib.Path(self.tmp.name)
        self.s = Store(p / 'data', p / 'secrets')
        self.s.db.execute("INSERT INTO accounts VALUES('a',?,X'00',0)", (json.dumps({k: ACCOUNT[k] for k in ('email', 'aliases', 'name', 'sent', 'drafts')}),))
        self.s.account = lambda id: dict(ACCOUNT)
        self.s.db.execute("UPDATE settings SET v=0 WHERE k='suspended'"); self.s.db.execute("UPDATE settings SET v=1 WHERE k='live'")
        self.server = FakeServer()
        self.patch = patch('scheduler.Mail', side_effect=self.server.mail); self.patch.start()
        self.deliver = patch('scheduler.deliver'); self.d = self.deliver.start()

    def tearDown(self):
        self.deliver.stop(); self.patch.stop(); self.s.db.close(); self.s.lockfile.close(); self.tmp.cleanup()

    def add(self, raw):
        uid = self.server.next_uid; self.server.boxes['Drafts'][uid] = raw; self.server.next_uid += 1
        return uid

    def job(self): return self.s.rows('SELECT * FROM jobs')[0]

    def test_future_draft_waits(self):
        self.add(draft(int(time.time() + 3600) * 1000))
        self.s.scan_drafts()
        self.d.assert_not_called()
        self.assertEqual(self.job()['status'], 'draft-waiting')
        self.assertEqual(len(self.server.boxes['Drafts']), 1)

    def test_due_draft_sent_filed_and_removed_once(self):
        self.add(draft(int(time.time() - 5) * 1000))
        self.s.scan_drafts(); self.s.scan_drafts()
        self.d.assert_called_once()
        sent_raw = self.d.call_args.args[1]
        self.assertNotIn(b'X-Macos-Native-Send-At', sent_raw); self.assertNotIn(b'X-Mozilla', sent_raw); self.assertNotIn(b'X-Identity-Key', sent_raw)
        self.assertNotIn(b'2024', sent_raw)
        self.assertEqual(envelope(sent_raw, ACCOUNT)[1], ['to@example.com', 'hidden@example.com'])
        self.assertEqual(self.server.boxes['Drafts'], {})
        (copy,) = self.server.boxes['Sent'].values()
        self.assertEqual(str(parse(copy)['Message-ID']), '<d1@example.com>')
        self.assertNotIn(b'X-Macos-Native-Send-At', copy)
        self.assertEqual((self.job()['status'], self.job()['note']), ('sent', 'Sent from Drafts; filed in Sent'))

    def test_dry_run_and_suspend_never_send(self):
        self.add(draft(int(time.time() - 5) * 1000))
        self.s.db.execute("UPDATE settings SET v=0 WHERE k='live'")
        self.s.scan_drafts()
        self.assertIn('Dry run', self.job()['note'])
        self.s.db.execute("UPDATE settings SET v=1 WHERE k='live'"); self.s.db.execute("UPDATE settings SET v=1 WHERE k='suspended'")
        self.s.scan_drafts()
        self.d.assert_not_called()
        self.assertEqual(len(self.server.boxes['Drafts']), 1)

    def test_paused_account_skipped(self):
        self.add(draft(int(time.time() - 5) * 1000))
        self.s.db.execute("UPDATE accounts SET paused=1")
        self.s.scan_drafts()
        self.d.assert_not_called()

    def test_removed_or_rescheduled(self):
        uid = self.add(draft(int(time.time() + 3600) * 1000))
        self.s.scan_drafts()
        later = int(time.time() + 7200)
        self.server.boxes['Drafts'][uid] = draft(later * 1000)
        self.s.scan_drafts()
        self.assertEqual(self.job()['due'], later)
        del self.server.boxes['Drafts'][uid]
        self.s.scan_drafts()
        self.assertEqual(self.job()['status'], 'cancelled')

    def test_explicit_rejection_retries_later(self):
        self.add(draft(int(time.time() - 5) * 1000))
        self.d.side_effect = SafeRetry('Recipient refused; no DATA sent')
        self.s.scan_drafts(); self.s.scan_drafts()
        self.assertEqual(self.d.call_count, 1)
        self.assertEqual(self.job()['status'], 'draft-retry')
        self.assertEqual(len(self.server.boxes['Drafts']), 1)

    def test_uncertain_never_resends(self):
        self.add(draft(int(time.time() - 5) * 1000))
        self.d.side_effect = Uncertain('lost')
        self.s.scan_drafts(); self.s.scan_drafts()
        self.assertEqual(self.d.call_count, 1)
        self.assertEqual(self.job()['status'], 'uncertain')

    def test_already_in_sent_blocks(self):
        raw = draft(int(time.time() - 5) * 1000)
        self.add(raw); self.server.boxes['Sent'][99] = raw
        self.s.scan_drafts()
        self.d.assert_not_called()
        self.assertEqual(self.job()['status'], 'attention')

    def test_draft_changed_before_data_blocks(self):
        uid = self.add(draft(int(time.time() - 5) * 1000))
        def edit_then_check(a, raw, final):
            self.server.boxes['Drafts'][uid] = draft(int(time.time() - 5) * 1000, subject=b'Edited')
            final()
        self.d.side_effect = edit_then_check
        self.s.scan_drafts()
        self.assertEqual(self.job()['status'], 'attention')
        self.assertEqual(self.server.boxes['Sent'], {})

    def test_cleanup_failure_finishes_later_without_resend(self):
        self.add(draft(int(time.time() - 5) * 1000))
        self.server.fail_delete = 1
        self.s.scan_drafts()
        self.assertIn('requires review', self.job()['note'])
        self.s.scan_drafts()
        self.d.assert_called_once()
        self.assertEqual(self.server.boxes['Drafts'], {})
        self.assertEqual(len(self.server.boxes['Sent']), 1)
        self.assertEqual(self.job()['note'], 'Sent from Drafts; filed in Sent')

    def test_unscheduled_drafts_ignored(self):
        self.add(draft(0).replace(b'X-Macos-Native-Send-At: 0\r\n', b''))
        self.add(draft('soon'))
        self.s.scan_drafts()
        self.assertEqual(self.s.rows('SELECT * FROM jobs'), [])

    def test_dashboard_does_not_move_a_native_scheduled_draft(self):
        raw = draft(int(time.time() + 3600) * 1000)
        uid = self.add(raw)
        with self.assertRaises(Problem):
            self.s.schedule('a', uid, 1, int(time.time()) + 7200, digest(raw))
        self.assertIn(uid, self.server.boxes['Drafts'])
        self.assertEqual(self.s.rows('SELECT * FROM jobs'), [])


if __name__ == '__main__':
    unittest.main()
