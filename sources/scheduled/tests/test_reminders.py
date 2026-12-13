import json, pathlib, tempfile, time, unittest
from unittest.mock import patch

from scheduler import Mail, Problem, Store, mailbox_arg, parse
from fake_mail import FakeServer

ACCOUNT = {'id': 'a', 'paused': False, 'email': 'me@example.com', 'aliases': [],
           'sent': 'Sent', 'drafts': 'Drafts', 'remind_folder': 'Remind Me', 'name': 'Me'}


def reminder(due, destination='INBOX', mid='<r1@example.com>'):
    from urllib.parse import quote
    return (b'From: me@example.com\r\nTo: me@example.com\r\nMessage-ID: ' + mid.encode() +
            b'\r\nSubject: Reminder\r\nX-Macos-Native-Remind-At: ' + str(due).encode() +
            b'\r\nX-Macos-Native-Remind-Back: ' + quote(destination, safe='').encode() +
            b'\r\nContent-Type: text/plain\r\n\r\nBody\r\n')


class ReminderTests(unittest.TestCase):
    def test_international_mailbox_names(self):
        self.assertEqual(mailbox_arg('Recordármelo'), '"Record&AOE-rmelo"')
        self.assertEqual(mailbox_arg('AT&T'), '"AT&-T"')
        self.assertEqual(mailbox_arg('Record&AOE-rmelo'), '"Record&AOE-rmelo"')

    def test_seen_flag_is_removed_and_verified(self):
        class Connection:
            def __init__(self): self.seen = True
            def uid(self, command, uid, *args):
                if command == 'STORE': self.seen = False
                if command == 'FETCH': return 'OK', [b'1 (UID 3 FLAGS (' + (b'\\Seen' if self.seen else b'') + b'))']
                return 'OK', [b'']
        mail = Mail.__new__(Mail); mail.c = Connection()
        mail.mark_unread(3)
        self.assertEqual(mail.flags(3), [])
        mail.c.uid = lambda command, uid, *args: ('OK', [b'1 (UID 3 FLAGS (\\SEEN))']) if command == 'FETCH' else ('OK', [b''])
        with self.assertRaises(Problem): mail.mark_unread(3)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); p = pathlib.Path(self.tmp.name)
        self.store = Store(p / 'data', p / 'secrets')
        self.store.db.execute("INSERT INTO accounts VALUES('a',?,X'00',0)",
                              (json.dumps({k: ACCOUNT[k] for k in ('email', 'aliases', 'name', 'sent', 'drafts')}),))
        self.store.account = lambda _: dict(ACCOUNT)
        self.store.db.execute("UPDATE settings SET v=0 WHERE k='suspended'")
        self.server = FakeServer()
        self.server.boxes.update({'Remind Me': {}, 'INBOX': {}})
        self.mail_patch = patch('scheduler.Mail', side_effect=self.server.mail); self.mail_patch.start()

    def tearDown(self):
        self.mail_patch.stop(); self.store.db.close(); self.store.lockfile.close(); self.tmp.cleanup()

    def add(self, raw):
        self.server.boxes['Remind Me'][1] = raw

    def test_due_reminder_returns_unread_once_without_headers(self):
        self.add(reminder((int(time.time()) - 5) * 1000))
        self.store.scan_reminders(); self.store.scan_reminders()
        self.assertEqual(self.server.boxes['Remind Me'], {})
        (uid, raw), = self.server.boxes['INBOX'].items()
        self.assertIn(uid, self.server.unread)
        self.assertNotIn(b'X-Macos-Native-Remind-', raw)
        self.assertEqual(str(parse(raw)['Message-ID']), '<r1@example.com>')
        self.assertEqual(self.store.rows('SELECT status,note FROM reminders'),
                         [{'status': 'returned', 'note': 'Returned unread'}])

    def test_future_reminder_waits_and_does_not_require_live_smtp(self):
        self.add(reminder((int(time.time()) + 3600) * 1000))
        self.store.scan_reminders()
        self.assertEqual(self.server.boxes['INBOX'], {})
        self.assertEqual(self.store.rows('SELECT * FROM reminders'), [])
        self.server.boxes['Remind Me'][1] = reminder((int(time.time()) - 5) * 1000)
        self.store.scan_reminders()
        self.assertEqual(len(self.server.boxes['INBOX']), 1)

    def test_existing_destination_copy_requires_review(self):
        raw = reminder((int(time.time()) - 5) * 1000)
        self.add(raw); self.server.boxes['INBOX'][2] = raw
        self.store.scan_reminders(); self.store.scan_reminders()
        self.assertEqual(len(self.server.boxes['INBOX']), 1)
        self.assertEqual(len(self.server.boxes['Remind Me']), 1)
        self.assertEqual(self.store.rows('SELECT status FROM reminders')[0]['status'], 'attention')

    def test_unknown_return_folder_is_not_created(self):
        self.add(reminder((int(time.time()) - 5) * 1000, 'Missing'))
        self.store.scan_reminders()
        self.assertNotIn('Missing', self.server.boxes)
        self.assertEqual(self.store.rows('SELECT status FROM reminders')[0]['status'], 'attention')

    def test_suspend_blocks_return(self):
        self.add(reminder((int(time.time()) - 5) * 1000))
        self.store.db.execute("UPDATE settings SET v=1 WHERE k='suspended'")
        self.store.scan_reminders()
        self.assertEqual(self.server.boxes['INBOX'], {})

    def test_unread_failure_keeps_source(self):
        self.add(reminder((int(time.time()) - 5) * 1000))
        with patch('fake_mail.FakeMail.mark_unread', side_effect=Problem('Still read')):
            self.store.scan_reminders()
        self.assertEqual(len(self.server.boxes['Remind Me']), 1)
        self.assertEqual(self.store.rows('SELECT status FROM reminders')[0]['status'], 'attention')

    def test_completed_history_keeps_50_and_unresolved_returns(self):
        for n in range(60):
            self.store.db.execute("INSERT INTO reminders(account,mid,at,status) VALUES(?,?,?,'returned')",
                                  ('a', f'<old-{n}@example.com>', n))
        self.store.db.execute("INSERT INTO reminders(account,mid,at,status) VALUES('a','<review@example.com>',61,'attention')")
        self.store.prune_history()
        self.assertEqual(self.store.one("SELECT count(*) AS n FROM reminders WHERE status='returned'")['n'], 50)
        self.assertEqual(self.store.one("SELECT status FROM reminders WHERE mid='<review@example.com>'")['status'], 'attention')


if __name__ == '__main__':
    unittest.main()
