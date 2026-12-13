import unittest, tempfile, pathlib, smtplib, ssl
from unittest.mock import patch, call
from scheduler import Store, Problem

CONFIG=dict(name='Test',email='me@example.com',imap_host='imap.example.com',imap_port='993',imap_user='me@example.com',imap_password='imap-secret',smtp_host='smtp.example.com',smtp_port='465',smtp_user='me@example.com',smtp_password='smtp-secret',drafts='Drafts',sent='Sent',aliases=[])
class AccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); p=pathlib.Path(self.tmp.name); self.s=Store(p/'data',p/'secrets')
    def tearDown(self):
        self.s.db.close(); self.s.lockfile.close(); self.tmp.cleanup()
    def test_success_no_mutations(self):
        with patch('scheduler.Mail') as m,patch('scheduler.smtp_connect') as smtp:
            result=self.s.test_account(CONFIG); self.assertTrue(result['ok'])
            im=m.return_value.__enter__.return_value
            self.assertEqual(im.select.call_args_list,[call('Drafts',readonly=True),call('Sent',readonly=True)])
            im.ensure.assert_not_called(); im.append.assert_not_called(); im.delete.assert_not_called()
            smtp.return_value.close.assert_called_once(); smtp.return_value.mail.assert_not_called(); smtp.return_value.rcpt.assert_not_called(); smtp.return_value.data.assert_not_called()
            self.assertEqual(self.s.accounts(),[])
    def test_imap_failure_still_tests_smtp(self):
        with patch('scheduler.Mail',side_effect=OSError('secret never returned')),patch('scheduler.smtp_connect') as smtp:
            r=self.s.test_account(CONFIG); self.assertFalse(r['imap']['ok']); self.assertTrue(r['smtp']['ok']); self.assertFalse(r['ok']); self.assertNotIn('secret never returned',str(r)); smtp.assert_called_once()
    def test_smtp_failure_prevents_save(self):
        with patch('scheduler.Mail') as m,patch('scheduler.smtp_connect',side_effect=smtplib.SMTPAuthenticationError(535,b'secret')):
            r=self.s.test_account(CONFIG); self.assertTrue(r['imap']['ok']); self.assertFalse(r['smtp']['ok']); self.assertNotIn('secret',str(r));
            with self.assertRaises(Problem): self.s.save_account(CONFIG)
            m.return_value.__enter__.return_value.ensure.assert_not_called(); self.assertEqual(self.s.accounts(),[])
    def test_tls_error(self):
        with patch('scheduler.Mail',side_effect=ssl.SSLCertVerificationError('bad cert')),patch('scheduler.smtp_connect'):
            self.assertIn('certificate',self.s.test_account(CONFIG)['imap']['message'])
    def test_saved_credentials_reused_without_mutation(self):
        with patch('scheduler.Mail') as m,patch('scheduler.smtp_connect') as smtp:
            aid=self.s.save_account(CONFIG); m.reset_mock(); smtp.reset_mock()
            r=self.s.test_account(dict(id=aid,imap_user='',imap_password='',smtp_user='',smtp_password='')); self.assertTrue(r['ok'])
            self.assertEqual(smtp.call_args.args[0]['smtp_password'],'smtp-secret'); self.assertEqual(m.call_args.args[0]['imap_password'],'imap-secret'); m.return_value.__enter__.return_value.ensure.assert_not_called()
            self.assertNotIn('smtp-secret',str(self.s.accounts())); self.assertFalse((self.s.secret/'admin.token').exists())
    def test_update_retains_id_and_pauses(self):
        with patch('scheduler.Mail'),patch('scheduler.smtp_connect'):
            aid=self.s.save_account(CONFIG); self.assertEqual(self.s.save_account(dict(id=aid,smtp_password='new-secret')),aid); self.assertTrue(self.s.account(aid)['paused']); self.assertEqual(self.s.account(aid)['smtp_password'],'new-secret')
    def test_existing_account_gets_remind_folder_default(self):
        with patch('scheduler.Mail'),patch('scheduler.smtp_connect'):
            aid=self.s.save_account(CONFIG)
            self.s.db.execute("UPDATE accounts SET config=json_remove(config,'$.remind_folder') WHERE id=?",(aid,))
            self.assertEqual(self.s.account(aid)['remind_folder'],'Remind Me')
            self.assertEqual(self.s.accounts()[0]['remind_folder'],'Remind Me')
