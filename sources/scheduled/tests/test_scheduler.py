import unittest, tempfile, pathlib, uuid, time
from unittest.mock import patch, MagicMock
from scheduler import Store, clean, envelope, digest, Problem, Missing, Ambiguous, Uncertain, SafeRetry, PermanentFailure, deliver
RAW=b'From: me@example.com\r\nTo: to@example.com\r\nBcc: hidden@example.com\r\nMessage-ID: <test@example.com>\r\nSubject: Example\r\nX-Umbrel-Scheduled-ID: test\r\nContent-Type: text/plain\r\n\r\nhello\r\n'
class TestSafety(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); p=pathlib.Path(self.tmp.name); self.s=Store(p/'data',p/'secrets'); self.s.db.execute("INSERT INTO accounts VALUES('a','{}',X'00',0)"); self.s.account=lambda id:{'id':'a','paused':False,'email':'me@example.com','aliases':[],'sent':'Sent','drafts':'Drafts'}; self.s.db.execute("INSERT INTO jobs(id,account,mid,hash,subject,due,status) VALUES('test','a','<test@example.com>',?,'Example',?,'scheduled')",(digest(RAW),int(time.time())-3600))
 def tearDown(self): self.s.db.close(); self.s.lockfile.close(); self.tmp.cleanup()
 def enable(self): self.s.db.execute("UPDATE settings SET v=0 WHERE k='suspended'"); self.s.db.execute("UPDATE settings SET v=1 WHERE k='live'")
 def status(self): return self.s.one("SELECT status FROM jobs WHERE id='test'")['status']
 def test_default_and_global_suspend(self):
  self.assertTrue(self.s.setting('suspended')); self.assertFalse(self.s.setting('live'))
  with patch('scheduler.Mail') as m: self.s.tick(); self.s.run('test',True); m.assert_not_called()
 def test_missing_cancels(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.deliver') as d:
   m.return_value.__enter__.return_value.scheduled.side_effect=Missing('gone'); self.s.tick(); d.assert_not_called(); self.assertEqual(self.status(),'cancelled')
 def test_imap_unavailable(self):
  self.enable()
  with patch('scheduler.Mail',side_effect=OSError),patch('scheduler.deliver') as d: self.s.tick(); d.assert_not_called(); self.assertEqual(self.status(),'retry')
 def test_overdue_and_no_retry_uncertain(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.deliver',side_effect=Uncertain('lost')) as d:
   im=m.return_value.__enter__.return_value; im.scheduled.return_value=(1,RAW); im.find.return_value=[]; self.s.tick(); self.assertEqual(self.status(),'uncertain'); self.s.tick(); self.s.run('test',True); self.assertEqual(d.call_count,1)
 def test_dry_run(self):
  self.s.db.execute("UPDATE settings SET v=0 WHERE k='suspended'")
  with patch('scheduler.Mail') as m,patch('scheduler.deliver') as d:
   im=m.return_value.__enter__.return_value; im.scheduled.return_value=(1,RAW); im.find.return_value=[]; self.s.tick(); d.assert_not_called(); self.assertEqual(self.status(),'scheduled')
 def test_last_check(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.smtp_connect') as c:
   im=m.return_value.__enter__.return_value; im.scheduled.side_effect=[(1,RAW),(1,RAW),Missing('gone')]; im.find.return_value=[]; c.return_value.mail.return_value=(250,b'ok'); c.return_value.rcpt.return_value=(250,b'ok'); self.s.tick(); c.return_value.data.assert_not_called(); self.assertEqual(self.status(),'cancelled')
 def test_cleanup_failure_never_resends(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.deliver') as d:
   im=m.return_value.__enter__.return_value; im.scheduled.return_value=(1,RAW); im.find.return_value=[]; im.append.side_effect=OSError(); self.s.tick(); self.assertEqual(self.status(),'sent'); self.s.tick(); self.s.run('test',True); self.assertEqual(d.call_count,1)
 def test_changed_content(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.deliver') as d:
   m.return_value.__enter__.return_value.scheduled.return_value=(1,RAW+b'x'); self.s.tick(); d.assert_not_called(); self.assertEqual(self.status(),'attention')
 def test_sent_copy_blocks(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.deliver') as d:
   im=m.return_value.__enter__.return_value; im.scheduled.return_value=(1,RAW); im.find.return_value=[(1,RAW)]; self.s.tick(); d.assert_not_called(); self.assertEqual(self.status(),'attention')
 def test_bcc(self):
  sender, recipients=envelope(RAW,self.s.account('a')); self.assertIn('hidden@example.com',recipients); self.assertNotIn(b'Bcc:',clean(RAW)); self.assertTrue(clean(RAW).endswith(b'hello\r\n'))
 def test_recipient_refusal_no_data(self):
  with patch('scheduler.smtp_connect') as c:
   c.return_value.mail.return_value=(250,b'ok'); c.return_value.rcpt.side_effect=[(250,b'ok'),(550,b'no')]
   with self.assertRaises(PermanentFailure): deliver(self.s.account('a'),RAW,lambda:None)
   c.return_value.data.assert_not_called()
 def test_permanent_failure_never_retries(self):
  self.enable()
  with patch('scheduler.Mail') as m,patch('scheduler.deliver',side_effect=PermanentFailure('Rejected')) as d:
   im=m.return_value.__enter__.return_value; im.scheduled.return_value=(1,RAW); im.find.return_value=[]
   self.s.tick(); self.s.tick()
   self.assertEqual(self.status(),'attention'); d.assert_called_once()
 def test_recovery_sending(self):
  self.s.status('test','sending'); self.s.db.close(); self.s.lockfile.close(); p=pathlib.Path(self.tmp.name); self.s=Store(p/'data',p/'secrets'); self.assertEqual(self.status(),'uncertain')
 def test_completed_history_keeps_50_and_unresolved_jobs(self):
  for n in range(60):
   self.s.db.execute("INSERT INTO jobs(id,account,mid,hash,subject,due,status,note) VALUES(?,?,?,?,?,?,?,?)",(f'old-{n}','a',f'<old-{n}@example.com>','','',n,'sent','SMTP accepted; cleanup complete'))
  self.s.db.execute("INSERT INTO jobs(id,account,mid,hash,subject,due,status,note) VALUES('review','a','<review@example.com>','','',0,'attention','Review required')")
  self.s.prune_history()
  self.assertEqual(self.s.one("SELECT count(*) AS n FROM jobs WHERE status='sent'")['n'],50)
  self.assertEqual(self.s.one("SELECT status FROM jobs WHERE id='review'")['status'],'attention')
  self.assertEqual(self.status(),'scheduled')
  self.assertEqual(self.s.rows("SELECT id FROM jobs WHERE id='old-59'"),[{'id':'old-59'}])
  self.assertEqual(self.s.rows("SELECT id FROM jobs WHERE id='old-0'"),[])
if __name__=='__main__': unittest.main()
