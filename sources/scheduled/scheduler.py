import os, base64, sqlite3, json, time, uuid, hashlib, imaplib, smtplib, ssl, re, contextlib, threading, email, email.policy, email.utils, fcntl, secrets
from urllib.parse import unquote
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from datetime import datetime

ROOT=Path(os.getenv('DATA_DIR','./data')); SECRET=Path(os.getenv('SECRET_DIR','./secrets'))
LOCK=threading.RLock(); PAUSE_REQUESTED=threading.Event(); TLS=ssl.create_default_context()
class Problem(Exception): pass
class Missing(Problem): pass
class Ambiguous(Problem): pass
class Uncertain(Problem): pass
class SafeRetry(Problem): pass
class PermanentFailure(Problem): pass

def private_file(path,n):
    if not path.exists():
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'wb') as f: f.write(secrets.token_bytes(n)); f.flush(); os.fsync(f.fileno())
    return path.read_bytes()
def now(): return int(time.time())
def digest(raw): return hashlib.sha256(raw).hexdigest()
def parse(raw): return email.message_from_bytes(raw,policy=email.policy.SMTP)
def clean(raw, add=None):
    # Preserve MIME body bytes; modify only top-level header fields.
    head, sep, body=raw.partition(b'\r\n\r\n')
    if not sep: raise Problem('Malformed MIME message')
    fields=re.split(br'\r\n(?![ \t])',head)
    remove={b'bcc',b'resent-bcc',b'x-umbrel-scheduled-id',b'x-umbrel-scheduled-at',b'x-umbrel-schedule-version',b'x-macos-native-send-at',b'x-halo-send-at'} if add is None else {b'x-umbrel-scheduled-id',b'x-umbrel-scheduled-at',b'x-umbrel-schedule-version',b'x-macos-native-send-at',b'x-halo-send-at'}
    # Bcc is retained in the private scheduled copy, never in SMTP DATA.
    if add is not None and 'Message-ID' in add: remove.add(b'message-id')
    fields=[f for f in fields if f.split(b':',1)[0].lower() not in remove and not (add is None and f.split(b':',1)[0].lower().startswith(b'x-mozilla-'))]
    if add: fields += [f'{k}: {v}'.encode('ascii') for k,v in add.items()]
    return b'\r\n'.join(fields)+sep+body

STRICT_FIELDS={'from','sender','reply-to','to','cc','bcc','subject','message-id','in-reply-to','references','x-umbrel-scheduled-id','x-umbrel-scheduled-at'}
def field_values(m,name):
    try: return [re.sub(r'\s+',' ',str(v)).strip() for v in m.get_all(name,[])]
    except Exception: return [re.sub(r'\s+',' ',x).strip() for k,x in m.raw_items() if k.lower()==name]
def part_body(part):
    data=part.get_payload(decode=True) or b''
    if part.get_content_maintype()=='text': data=b'\n'.join(x.rstrip() for x in re.split(rb'\r\n|\r|\n',data)).rstrip()
    return data
def stored_difference(ours,theirs):
    # IMAP servers may refold headers, add their own fields or re-encode MIME parts on APPEND.
    # The stored copy is what gets delivered, so it must carry the same fields and decoded content.
    a,b=parse(ours),parse(theirs)
    names={k.lower() for k in a.keys()}|(STRICT_FIELDS&{k.lower() for k in b.keys()})
    for name in sorted(names-{'content-type','content-transfer-encoding','mime-version'}):
        if field_values(a,name)!=field_values(b,name): return f'header {name}'
    pa,pb=[x for x in a.walk() if not x.is_multipart()],[x for x in b.walk() if not x.is_multipart()]
    if len(pa)!=len(pb): return f'MIME parts {len(pa)} vs {len(pb)}'
    for i,(x,y) in enumerate(zip(pa,pb),1):
        for key in (lambda p:p.get_content_type(),lambda p:p.get_content_charset(),lambda p:p.get_filename(),lambda p:p.get_content_disposition(),lambda p:field_values(p,'content-id')):
            if key(x)!=key(y): return f'part {i} ({x.get_content_type()}) metadata'
        if part_body(x)!=part_body(y): return f'part {i} ({x.get_content_type()}) content'
    return None
def check_stored(ours,theirs):
    if theirs==ours: return
    reason=stored_difference(ours,theirs)
    if reason: raise Problem(f'Provider changed the stored message ({reason}); review Scheduled folder')

def envelope(raw,account):
    m=parse(raw)
    if any(k.lower().startswith('resent-') for k in m.keys()): raise Problem('Resent messages unsupported')
    sender=email.utils.getaddresses(m.get_all('From',[])); allowed={account['email'].lower(),*[x.lower() for x in account.get('aliases',[])]}
    if len(sender)!=1 or sender[0][1].lower() not in allowed: raise Problem('Unauthorized From')
    recipients=list(dict.fromkeys(a for _,a in email.utils.getaddresses(sum((m.get_all(k,[]) for k in ['To','Cc','Bcc']),[])) if a))
    if not recipients or any(not x.isascii() or '@' not in x or '\n' in x or '\r' in x for x in recipients+[sender[0][1]]): raise Problem('Missing or unsupported SMTP addresses')
    return sender[0][1],recipients

def normalize_crlf(raw): return re.sub(rb'\r\n|\r|\n',b'\r\n',raw)
def reminder_content(raw):
    head,sep,body=raw.partition(b'\r\n\r\n')
    if not sep: raise Problem('Malformed reminder message')
    fields=re.split(br'\r\n(?![ \t])',head)
    fields=[f for f in fields if f.split(b':',1)[0].lower() not in (b'x-macos-native-remind-at',b'x-macos-native-remind-back')]
    return b'\r\n'.join(fields)+sep+body

def header_time(message,name):
    values=message.get_all(name,[])
    if len(values)!=1 or not re.fullmatch(r'[0-9]{12,16}',str(values[0]).strip()): return None
    value=int(str(values[0]).strip())
    return value if value>0 else None

DRAFT_HEADER='X-Macos-Native-Send-At'
DRAFT_PENDING=('draft-waiting','draft-retry')
DRAFT_ONLY_FIELDS={b'x-macos-native-send-at',b'x-halo-send-at',b'x-identity-key',b'x-account-key',b'date'}
def draft_outgoing(raw):
    # Thunderbird (halo.spaces) drafts: drop client bookkeeping and date the message at send time.
    head,sep,body=normalize_crlf(raw).partition(b'\r\n\r\n')
    if not sep: raise Problem('Malformed MIME message')
    fields=[f for f in re.split(br'\r\n(?![ \t])',head) if f.split(b':',1)[0].lower() not in DRAFT_ONLY_FIELDS and not f.lower().startswith(b'x-mozilla-')]
    fields.append(b'Date: '+email.utils.formatdate(localtime=True).encode('ascii'))
    return b'\r\n'.join(fields)+sep+body
def draft_due(value):
    return int(value)//1000 if re.fullmatch(r'\d{10,16}',value or '') else None
MONTHS=('Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec')
def imap_date(ts): d=datetime.fromtimestamp(ts,__import__('datetime').timezone.utc); return f'{d.day}-{MONTHS[d.month-1]}-{d.year}'
def written_at(raw):
    # Lower bound for where a copy of this message could appear in Sent or Drafts.
    try: return int(email.utils.parsedate_to_datetime(str(parse(raw).get('Date'))).timestamp())-2*86400
    except Exception: return now()-30*86400

def quote(s): return '"'+s.replace('\\','\\\\').replace('"','\\"')+'"'
def mailbox_arg(name):
    out=[]; pending=[]
    def flush():
        if pending:
            encoded=base64.b64encode(''.join(pending).encode('utf-16-be')).rstrip(b'=').replace(b'/',b',').decode('ascii')
            out.append('&'+encoded+'-'); pending.clear()
    i=0
    while i<len(name):
        char=name[i]
        if char=='&':
            match=re.match(r'&(?:[A-Za-z0-9+,]+)?-',name[i:])
            flush()
            if match:
                out.append(match.group()); i+=len(match.group()); continue
            out.append('&-')
        elif 0x20<=ord(char)<=0x7e:
            flush(); out.append(char)
        else: pending.append(char)
        i+=1
    flush()
    return quote(''.join(out))
class Mail:
    def __init__(self,a): self.a=a
    def __enter__(self):
        self.c=imaplib.IMAP4_SSL(self.a['imap_host'],self.a['imap_port'],ssl_context=TLS,timeout=20)
        try: self.c.login(self.a['imap_user'],self.a['imap_password'])
        except: self.c.shutdown(); raise
        return self
    def __exit__(self,*args):
        with contextlib.suppress(Exception): self.c.logout()
    def ok(self,result):
        if result[0]!='OK': raise Problem('IMAP operation failed')
        return result[1]
    def select(self,box,readonly=False):
        self.ok(self.c.select(mailbox_arg(box),readonly=readonly))
        vals=self.c.response('UIDVALIDITY')[1]
        if not vals or not vals[0]: raise Problem('Missing UIDVALIDITY')
        return int(vals[0])
    def search(self,*args): return self.ok(self.c.uid('SEARCH',None,*args))[0].split()
    def fetch(self,uid):
        data=self.ok(self.c.uid('FETCH',str(int(uid)),'(UID FLAGS BODY.PEEK[])'))
        rows=[x for x in data if isinstance(x,tuple)]
        if not rows: raise Missing('Message missing')
        if len(rows)!=1: raise Ambiguous('Ambiguous IMAP response')
        flags=re.search(br'FLAGS \(([^)]*)\)',rows[0][0]);
        if not flags: raise Problem('Missing IMAP flags')
        if b'\\Deleted' in flags.group(1).split(): raise Missing('Message deleted')
        return rows[0][1]
    def header_values(self,uids,header):
        out=[]
        for i in range(0,len(uids),400):
            data=self.ok(self.c.uid('FETCH',b','.join(uids[i:i+400]).decode(),f'(UID BODY.PEEK[HEADER.FIELDS ({header.upper()})])'))
            for item in data:
                if not isinstance(item,tuple): continue
                uid=re.search(rb'UID (\d+)',item[0])
                if uid: out.append((uid.group(1),str(parse(item[1]).get(header,'')).strip()))
        return out
    def find(self,box,header,value,since=None,scan_all=False):
        # Some providers (Zoho) return nothing for SEARCH HEADER on custom or even
        # standard fields, so candidates also come from reading the header itself.
        self.select(box); ids=set(self.search('UNDELETED','HEADER',header,quote(value)))
        if scan_all: ids.update(self.search('UNDELETED'))
        elif since is not None: ids.update(self.search('UNDELETED','SINCE',imap_date(since)))
        ids=sorted(ids,key=int); out=[]
        for uid,found in self.header_values(ids,header) if ids else []:
            if found!=value: continue
            try: raw=self.fetch(uid)
            except Missing: continue
            if str(parse(raw).get(header,''))==value: out.append((int(uid),raw))
        return out
    def with_header(self,box,header):
        self.select(box); ids=self.search('UNDELETED')
        for offset in range(0,len(ids),100):
            self.select(box)
            headers=self.header_values(ids[offset:offset+100],header)
            for uid,value in headers:
                if not value: continue
                try: yield int(uid),value,self.fetch_in(box,uid)
                except Missing: continue
    def fetch_in(self,box,uid):
        self.select(box); return self.fetch(uid)
    def delete_in(self,box,uid):
        self.select(box); self.delete(uid)
    def scheduled(self,sid):
        rows=self.find('Scheduled','X-Umbrel-Scheduled-ID',sid,scan_all=True)
        if not rows: raise Missing('No longer in Scheduled')
        if len(rows)!=1: raise Ambiguous('Multiple scheduled copies')
        return rows[0]
    def ensure(self):
        status,_=self.c.select('"Scheduled"')
        if status!='OK': self.ok(self.c.create('"Scheduled"')); self.select('Scheduled')
        self.ok(self.c.subscribe('"Scheduled"'))
    def append(self,box,raw,flags=None): self.ok(self.c.append(mailbox_arg(box),flags,None,raw))
    def flags(self,uid):
        data=self.ok(self.c.uid('FETCH',str(int(uid)),'(UID FLAGS)'))
        for item in data:
            row=item[0] if isinstance(item,tuple) else item
            if not isinstance(row,bytes): continue
            match=re.search(br'FLAGS \(([^)]*)\)',row)
            if match: return match.group(1).split()
        raise Problem('Could not verify IMAP flags')
    def mark_unread(self,uid):
        self.ok(self.c.uid('STORE',str(int(uid)),'-FLAGS.SILENT','(\\Seen)'))
        if any(flag.lower()==b'\\seen' for flag in self.flags(uid)): raise Problem('Returned message is still read')
    def delete(self,uid):
        self.ok(self.c.uid('STORE',str(uid),'+FLAGS.SILENT','(\\Deleted)'))
        if 'UIDPLUS' in self.c.capabilities: self.ok(self.c.uid('EXPUNGE',str(uid)))
        try: self.fetch(uid)
        except Missing: return
        raise Problem('Could not confirm removal')

def smtp_connect(a):
    c=smtplib.SMTP_SSL(a['smtp_host'],a['smtp_port'],timeout=20,context=TLS) if a['smtp_port']==465 else smtplib.SMTP(a['smtp_host'],a['smtp_port'],timeout=20)
    try:
        c.ehlo()
        if a['smtp_port']!=465: c.starttls(context=TLS); c.ehlo()
        c.login(a['smtp_user'],a['smtp_password']); return c
    except: c.close(); raise

def connection_error(e,protocol):
    if isinstance(e,ssl.SSLCertVerificationError): return 'TLS certificate verification failed.'
    if isinstance(e,ssl.SSLError): return 'TLS negotiation failed.'
    if isinstance(e,(smtplib.SMTPAuthenticationError,imaplib.IMAP4.error)): return 'Authentication or mailbox access failed. Check username, app password and IMAP access.'
    if isinstance(e,smtplib.SMTPNotSupportedError): return 'Required SMTP authentication or STARTTLS unavailable.'
    if isinstance(e,(TimeoutError,OSError)): return 'Connection failed or timed out. Check server, port and network.'
    return protocol+' connection or mailbox validation failed.'

def test_connections(a):
    # No APPEND, CREATE, STORE, MAIL FROM, RCPT TO or DATA. Read-only mailbox checks.
    result={}
    try:
        with Mail(a) as m:
            m.select(a['drafts'],readonly=True); m.select(a['sent'],readonly=True)
        result['imap']={'ok':True,'message':'TLS, authentication, Drafts and Sent access verified.'}
    except Exception as e: result['imap']={'ok':False,'message':connection_error(e,'IMAP')}
    try:
        c=smtp_connect(a); c.close()
        result['smtp']={'ok':True,'message':'TLS and authentication verified. No email sent.'}
    except Exception as e: result['smtp']={'ok':False,'message':connection_error(e,'SMTP')}
    result['ok']=result['imap']['ok'] and result['smtp']['ok']
    return result

def deliver(a,raw,final):
    sender,rcpts=envelope(raw,a); payload=clean(raw)
    try: c=smtp_connect(a)
    except smtplib.SMTPResponseException as e:
        if 500<=e.smtp_code<600: raise PermanentFailure('SMTP authentication or connection rejected permanently') from e
        raise SafeRetry('SMTP connection/authentication failed') from e
    except Exception as e: raise SafeRetry('SMTP connection/authentication failed') from e
    try:
        code,_=c.mail(sender)
        if code!=250:
            if 500<=code<600: raise PermanentFailure('MAIL FROM rejected permanently')
            raise SafeRetry('MAIL FROM refused')
        for rcpt in rcpts:
            code,_=c.rcpt(rcpt)
            if code not in (250,251):
                if 500<=code<600: raise PermanentFailure('Recipient rejected permanently; no DATA sent')
                raise SafeRetry('Recipient refused; no DATA sent')
        final() # Fresh IMAP verification after SMTP envelope, directly before DATA.
        try: code,_=c.data(payload)
        except smtplib.SMTPDataError as e:
            if 500<=e.smtp_code<600: raise PermanentFailure('SMTP permanently rejected DATA') from e
            if 400<=e.smtp_code<500: raise SafeRetry('SMTP explicitly rejected DATA') from e
            raise Uncertain('Unknown DATA outcome') from e
        except Exception as e: raise Uncertain('Connection lost during DATA') from e
        if code!=250:
            if 500<=code<600: raise PermanentFailure('SMTP permanently rejected DATA')
            if 400<=code<500: raise SafeRetry('SMTP explicitly rejected DATA')
            raise Uncertain('Unexpected SMTP response')
    except Problem: raise
    except Exception as e: raise Uncertain('Unknown SMTP stage') from e
    finally:
        with contextlib.suppress(Exception): c.close()

class Store:
    def __init__(self,root=ROOT,secret=SECRET):
        self.root=Path(root); self.secret=Path(secret)
        for p in [self.root,self.secret]: p.mkdir(parents=True,exist_ok=True); p.chmod(0o700)
        self.lockfile=open(self.root/'worker.lock','a'); fcntl.flock(self.lockfile,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.key=private_file(self.secret/'master.key',32)
        self.db=sqlite3.connect(self.root/'scheduler.sqlite',check_same_thread=False,isolation_level=None); self.db.row_factory=sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY, config TEXT NOT NULL, vault BLOB NOT NULL, paused INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES accounts(id), mid TEXT NOT NULL, hash TEXT NOT NULL, subject TEXT NOT NULL, due INTEGER NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', retry INTEGER NOT NULL DEFAULT 0, UNIQUE(account,mid));
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v INTEGER NOT NULL);
        INSERT OR IGNORE INTO settings VALUES('suspended',1),('live',0);
        UPDATE jobs SET status='uncertain',note='Restart during SMTP; do not retry' WHERE status='sending';
        CREATE TABLE IF NOT EXISTS reminders(account TEXT NOT NULL, mid TEXT NOT NULL, at INTEGER NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', PRIMARY KEY(account,mid,at));
        UPDATE jobs SET status='attention',note='Interrupted scheduling/editing; manual review' WHERE status IN ('staging','editing');''')
        self.db.execute("UPDATE reminders SET status='attention',note='Interrupted return; review both folders' WHERE status='staging'")
        columns={r['name'] for r in self.rows('PRAGMA table_info(jobs)')}
        if 'client_key' not in columns: self.db.execute('ALTER TABLE jobs ADD COLUMN client_key TEXT')
        if 'source' not in columns: self.db.execute('ALTER TABLE jobs ADD COLUMN source TEXT')
        self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS jobs_client_key ON jobs(client_key) WHERE client_key IS NOT NULL')
        self.prune_history()
    def rows(self,sql,args=()): return [dict(x) for x in self.db.execute(sql,args)]
    def prune_history(self):
        completed="status='cancelled' OR (status='sent' AND note IN ('SMTP accepted; cleanup complete','Sent from Drafts; filed in Sent'))"
        self.db.execute(f'DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE {completed} ORDER BY rowid DESC LIMIT -1 OFFSET 50)')
        self.db.execute("DELETE FROM reminders WHERE rowid IN (SELECT rowid FROM reminders WHERE status='returned' ORDER BY rowid DESC LIMIT -1 OFFSET 50)")
    def one(self,sql,args=()):
        r=self.rows(sql,args)
        if not r: raise Problem('Not found')
        return r[0]
    def setting(self,k): return bool(self.one('SELECT v FROM settings WHERE k=?',(k,))['v'])
    def account(self,id):
        r=self.one('SELECT * FROM accounts WHERE id=?',(id,)); a=json.loads(r['config']); a.setdefault('remind_folder','Remind Me'); v=r['vault']; a.update(json.loads(AESGCM(self.key).decrypt(v[:12],v[12:],id.encode()))); a.update(id=id,paused=bool(r['paused'])); return a
    def account_config(self,p):
        id=p.get('id') or str(uuid.uuid4()); old=self.account(id) if p.get('id') else {}; a={**old,**{k:v for k,v in p.items() if k in ['name','email','imap_host','imap_port','imap_user','imap_password','smtp_host','smtp_port','smtp_user','smtp_password','drafts','sent','remind_folder','aliases'] and v!=''}}
        a['remind_folder']=a.get('remind_folder') or 'Remind Me'
        for k in ['name','email','imap_host','imap_user','imap_password','smtp_host','smtp_user','smtp_password','drafts','sent']:
            if not isinstance(a.get(k),str) or not a[k] or any(c in a[k] for c in '\r\n\0'): raise Problem('Missing/invalid '+k)
        if not isinstance(a['remind_folder'],str) or any(c in a['remind_folder'] for c in '\r\n\0'): raise Problem('Invalid Remind Me mailbox')
        a['imap_port']=int(a.get('imap_port',993)); a['smtp_port']=int(a.get('smtp_port',465)); a['aliases']=a.get('aliases',[])
        if a['drafts']==a['sent'] or 'Scheduled' in (a['drafts'],a['sent']): raise Problem('Distinct mailboxes required')
        if a['remind_folder'] in (a['drafts'],a['sent'],'Scheduled'): raise Problem('Distinct Remind Me mailbox required')
        if old and any(a[k]!=old[k] for k in ('email','imap_host','imap_port','imap_user')): raise Problem('Mailbox identity cannot change; create another account')
        for row in self.rows('SELECT id FROM accounts WHERE id<>?',(id,)):
            other=self.account(row['id'])
            if (other['imap_host'].lower(),other['imap_user'].lower())==(a['imap_host'].lower(),a['imap_user'].lower()): raise Problem('Mailbox already registered')
        if not 1<=a['imap_port']<=65535 or not 1<=a['smtp_port']<=65535: raise Problem('Invalid port')
        return id,a
    def test_account(self,p):
        _,a=self.account_config(p)
        return test_connections(a)
    def save_account(self,p):
        id,a=self.account_config(p)
        result=test_connections(a)
        if not result['ok']: raise Problem('; '.join(k.upper()+': '+v['message'] for k,v in result.items() if k in ('imap','smtp') and not v['ok']))
        with Mail(a) as m: m.ensure()
        vault={k:a.pop(k) for k in ('imap_password','smtp_password','imap_user','smtp_user')}; nonce=os.urandom(12); enc=nonce+AESGCM(self.key).encrypt(nonce,json.dumps(vault).encode(),id.encode()); a.pop('id',None); a.pop('paused',None)
        self.db.execute('INSERT INTO accounts VALUES(?,?,?,0) ON CONFLICT(id) DO UPDATE SET config=excluded.config,vault=excluded.vault,paused=1',(id,json.dumps(a),enc)); return id
    def accounts(self):
        return [{'remind_folder':'Remind Me',**json.loads(r['config']),'id':r['id'],'paused':bool(r['paused'])} for r in self.rows('SELECT id,config,paused FROM accounts')]
    def status(self,id,status,note='',retry=0):
        self.db.execute('UPDATE jobs SET status=?,note=?,retry=? WHERE id=?',(status,note,retry,id))
        if status=='cancelled' or (status=='sent' and note in ('SMTP accepted; cleanup complete','Sent from Drafts; filed in Sent')): self.prune_history()
    def schedule(self,aid,uid,validity,due,expected_hash):
        a=self.account(aid); sid=str(uuid.uuid4()); mid=f'<{sid}@umbrel-scheduler.invalid>'
        if due<=now(): raise Problem('Choose a future time')
        with Mail(a) as m:
            if m.select(a['drafts'])!=int(validity): raise Problem('Draft list changed; refresh')
            raw=m.fetch(uid);
            if digest(raw)!=expected_hash: raise Problem('Draft changed since listing; reload')
            original=parse(raw); envelope(raw,a)
            if any(str(k).lower().startswith('x-send-later-') for k in original.keys()): raise Problem('Native/other scheduled draft not supported')
            if original.get_all(DRAFT_HEADER) or original.get_all('X-Halo-Send-At'): raise Problem('This draft is already scheduled in Thunderbird')
            mid=str(original.get('Message-ID') or mid)
            if not re.fullmatch(r'<[^<>\s]+@[^<>\s]+>',mid) or not mid.isascii(): raise Problem('Invalid Message-ID')
            self.db.execute('INSERT INTO jobs(id,account,mid,hash,subject,due,status) VALUES(?,?,?,?,?,?,?)',(sid,aid,mid,'',str(original.get('Subject',''))[:300],due,'staging'))
            try:
                scheduled=clean(raw,{'Message-ID':mid,'X-Umbrel-Scheduled-ID':sid,'X-Umbrel-Scheduled-At':datetime.fromtimestamp(due, __import__('datetime').timezone.utc).isoformat()})
                m.ensure(); m.append('Scheduled',scheduled,'(\\Seen)'); _,remote=m.scheduled(sid)
                check_stored(scheduled,remote); envelope(remote,a)
                if m.select(a['drafts'])!=int(validity) or m.fetch(uid)!=raw: raise Problem('Draft changed')
                m.delete(uid)
                self.db.execute('UPDATE jobs SET hash=?,status=? WHERE id=?',(digest(remote),'scheduled',sid))
            except Exception: self.status(sid,'attention','Scheduling incomplete; check Drafts and Scheduled'); raise
        return sid
    def drafts(self,aid):
        a=self.account(aid); out=[]
        with Mail(a) as m:
            v=m.select(a['drafts']); ids=m.search('UNDELETED')[-50:]
            for uid in reversed(ids):
                try: raw=m.fetch(uid); msg=parse(raw); out.append({'uid':int(uid),'validity':v,'hash':digest(raw),'subject':str(msg.get('Subject','')),'to':str(msg.get('To',''))})
                except Missing: pass
        return out
    def verify(self,m,j,a):
        uid,raw=m.scheduled(j['id'])
        if digest(raw)!=j['hash'] or str(parse(raw).get('Message-ID',''))!=j['mid']: raise Ambiguous('Scheduled content changed')
        since=written_at(raw)
        if m.find(a['sent'],'Message-ID',j['mid'],since): raise Ambiguous('Message-ID already found in Sent')
        if m.find(a['drafts'],'Message-ID',j['mid'],scan_all=True): raise Ambiguous('A matching draft still exists')
        uid2,raw2=m.scheduled(j['id'])
        if digest(raw2)!=j['hash']: raise Ambiguous('Scheduled content changed')
        return uid2,raw2
    def run(self,id,force=False):
        j=self.one('SELECT * FROM jobs WHERE id=?',(id,)); a=self.account(j['account'])
        if PAUSE_REQUESTED.is_set() or self.setting('suspended') or a['paused'] or j['status'] not in ('scheduled','retry') or (not force and (j['due']>now() or j['retry']>now())): return
        try:
            with Mail(a) as m:
                _,raw=self.verify(m,j,a)
                if not self.setting('live'): self.status(id,'scheduled','Dry run: validation passed; no SMTP delivery',now()+60); return
                self.status(id,'sending','SMTP attempt journaled')
                def final():
                    if PAUSE_REQUESTED.is_set() or self.setting('suspended') or self.account(j['account'])['paused']: raise Problem('Suspended')
                    self.verify(m,j,a)
                deliver(a,raw,final)
                self.status(id,'sent','SMTP accepted; cleanup pending')
                try:
                    if not m.find(a['sent'],'Message-ID',j['mid'],written_at(raw)): m.append(a['sent'],clean(raw,{}),'(\\Seen)')
                    uid2,remote=m.scheduled(id)
                    if digest(remote)!=j['hash']: raise Ambiguous('Changed after send')
                    m.delete(uid2); self.status(id,'sent','SMTP accepted; cleanup complete')
                except Exception: self.status(id,'sent','SMTP accepted; cleanup requires review')
        except Missing: self.status(id,'cancelled','No longer in Scheduled')
        except Ambiguous as e: self.status(id,'attention',str(e))
        except PermanentFailure as e: self.status(id,'attention',str(e))
        except Uncertain: self.status(id,'uncertain','SMTP outcome unknown; never auto-retry')
        except Exception as e:
            if self.one('SELECT status FROM jobs WHERE id=?',(id,))['status']=='sending' and not isinstance(e,(SafeRetry,Problem)):
                self.status(id,'uncertain','Unknown failure during delivery')
            else: self.status(id,'retry','Pre-delivery failure or explicit rejection; retry in 5 min',now()+300)
    def action(self,id,action,due=None):
        j=self.one('SELECT * FROM jobs WHERE id=?',(id,)); a=self.account(j['account']); s=j['status']
        if s not in ('scheduled','retry','paused'): raise Problem('Job not actionable; manual review required')
        if action=='pause': self.status(id,'paused')
        elif action=='resume':
            if s!='paused': raise Problem('Not paused')
            self.status(id,'scheduled')
        elif action=='send':
            if s=='paused' or PAUSE_REQUESTED.is_set() or self.setting('suspended') or a['paused']: raise Problem('Delivery suspended')
            self.run(id,True)
        elif action=='reschedule':
            if int(due)<=now(): raise Problem('Choose a future time')
            self.db.execute('UPDATE jobs SET due=?,retry=0 WHERE id=?',(int(due),id))
        elif action in ('edit','cancel'):
            self.status(id,'editing','Delivery blocked')
            try:
                with Mail(a) as m:
                    _,raw=m.scheduled(id)
                    if digest(raw)!=j['hash']: raise Ambiguous('Changed copy')
                    # Strip only scheduler metadata, preserve Bcc in the restored draft.
                    head,sep,body=raw.partition(b'\r\n\r\n'); fields=re.split(br'\r\n(?![ \t])',head)
                    restored=b'\r\n'.join(f for f in fields if not f.lower().startswith(b'x-umbrel-') and not f.lower().startswith(b'message-id:'))+b'\r\nMessage-ID: <'+str(uuid.uuid4()).encode()+b'@umbrel-scheduler.invalid>'+sep+body
                    m.append(a['drafts'],restored,'(\\Draft)'); uid,remote=m.scheduled(id)
                    if digest(remote)!=j['hash']: raise Ambiguous('Changed copy')
                    m.delete(uid)
                # Keep unique ledger ID; new scheduling of this draft is currently blocked by same Message-ID.
                self.status(id,'cancelled','Returned to Drafts; schedule again after editing')
            except Missing: self.status(id,'cancelled','No longer in Scheduled')
            except Exception: self.status(id,'attention','Edit/cancel interrupted; verify both folders'); raise
        else: raise Problem('Unknown action')
    def reconcile_pending(self):
        # Monitor removal/modification even while globally or individually suspended.
        with LOCK: jobs=self.rows("SELECT * FROM jobs WHERE status IN ('scheduled','retry','paused')")
        for j in jobs:
            with LOCK:
                current=self.one('SELECT * FROM jobs WHERE id=?',(j['id'],))
                if current['status'] not in ('scheduled','retry','paused'): continue
                try:
                    with Mail(self.account(j['account'])) as m:
                        _,raw=m.scheduled(j['id'])
                        if digest(raw)!=current['hash']: raise Ambiguous('Scheduled content changed')
                except Missing: self.status(j['id'],'cancelled','No longer in Scheduled')
                except Ambiguous as e: self.status(j['id'],'attention',str(e))
                except Exception: pass # Connection failure is not proof of deletion.
    def tick(self):
        with LOCK:
            if PAUSE_REQUESTED.is_set() or self.setting('suspended'): return
            jobs=self.rows("SELECT id FROM jobs WHERE status IN ('scheduled','retry') AND due<=? AND retry<=? ORDER BY due",(now(),now()))
        for j in jobs:
            if PAUSE_REQUESTED.is_set(): break
            with LOCK: self.run(j['id'])
    def scan_drafts(self):
        with LOCK:
            if PAUSE_REQUESTED.is_set() or self.setting('suspended'): return
            ids=[r['id'] for r in self.rows('SELECT id FROM accounts WHERE paused=0')]
        for aid in ids:
            if PAUSE_REQUESTED.is_set(): break
            with LOCK:
                try: self.scan_account_drafts(self.account(aid))
                except Exception: pass # Connection failure is not proof of anything; next cycle retries.
    def scan_account_drafts(self,a):
        with Mail(a) as m:
            found=m.with_header(a['drafts'],DRAFT_HEADER); seen=set()
            for uid,value,raw in found:
                due=draft_due(value); mid=str(parse(raw).get('Message-ID') or '')
                if due is None or not re.fullmatch(r'<[^<>\s]+@[^<>\s]+>',mid) or not mid.isascii(): continue
                seen.add(mid); subject=str(parse(raw).get('Subject',''))[:300]
                rows=self.rows('SELECT * FROM jobs WHERE account=? AND mid=?',(a['id'],mid))
                if not rows:
                    self.db.execute('INSERT INTO jobs(id,account,mid,hash,subject,due,status,note,source) VALUES(?,?,?,?,?,?,?,?,?)',(str(uuid.uuid4()),a['id'],mid,digest(raw),subject,due,'draft-waiting','Waiting in Drafts (Thunderbird)','drafts'))
                    j=self.one('SELECT * FROM jobs WHERE account=? AND mid=?',(a['id'],mid))
                else:
                    j=rows[0]
                    if j['source']!='drafts': continue
                    if j['status']=='sent':
                        if digest(raw)==j['hash']: self.finish_draft(m,a,j,uid,raw)
                        continue
                    if j['status'] not in DRAFT_PENDING: continue
                    if (j['due'],j['hash'],j['subject'])!=(due,digest(raw),subject):
                        self.db.execute("UPDATE jobs SET due=?,hash=?,subject=?,status='draft-waiting',note=?,retry=0 WHERE id=?",(due,digest(raw),subject,'Waiting in Drafts (Thunderbird)',j['id']))
                        j=self.one('SELECT * FROM jobs WHERE id=?',(j['id'],))
                if j['due']<=now() and j['retry']<=now(): self.send_draft(m,a,j,uid,raw)
            for j in self.rows("SELECT * FROM jobs WHERE account=? AND source='drafts' AND status IN ('draft-waiting','draft-retry')",(a['id'],)):
                if j['mid'] not in seen: self.release(j['id'],'Removed from Drafts or no longer scheduled')
    def send_draft(self,m,a,j,uid,raw):
        id=j['id']
        if not self.setting('live'): self.status(id,'draft-waiting','Dry run: due, not sent (live SMTP is off)'); return
        try:
            outgoing=draft_outgoing(raw); envelope(outgoing,a)
            if m.find(a['sent'],'Message-ID',j['mid'],written_at(raw)): raise Ambiguous('Message-ID already found in Sent')
            self.status(id,'sending','SMTP attempt journaled')
            def final():
                if PAUSE_REQUESTED.is_set() or self.setting('suspended') or self.account(a['id'])['paused']: raise Problem('Suspended')
                if m.fetch_in(a['drafts'],uid)!=raw: raise Ambiguous('Draft changed or removed before sending')
            deliver(a,outgoing,final)
            self.status(id,'sent','SMTP accepted; cleanup pending')
            self.finish_draft(m,a,self.one('SELECT * FROM jobs WHERE id=?',(id,)),uid,raw,outgoing)
        except Missing: self.release(id,'Removed from Drafts before sending')
        except Ambiguous as e: self.status(id,'attention',str(e))
        except PermanentFailure as e: self.status(id,'attention',str(e))
        except Uncertain: self.status(id,'uncertain','SMTP outcome unknown; never auto-retry')
        except Exception as e:
            if self.one('SELECT status FROM jobs WHERE id=?',(id,))['status']=='sending' and not isinstance(e,(SafeRetry,Problem)):
                self.status(id,'uncertain','Unknown failure during delivery')
            else: self.status(id,'draft-retry',f'Not sent: {e}; retry in 5 min',now()+300)
    def finish_draft(self,m,a,j,uid,raw,outgoing=None):
        try:
            if not m.find(a['sent'],'Message-ID',j['mid'],written_at(raw)): m.append(a['sent'],outgoing or draft_outgoing(raw),'(\\Seen)')
            if m.fetch_in(a['drafts'],uid)!=raw: raise Ambiguous('Draft changed after send')
            m.delete_in(a['drafts'],uid); self.status(j['id'],'sent','Sent from Drafts; filed in Sent')
        except Exception: self.status(j['id'],'sent','SMTP accepted; Sent/Drafts cleanup requires review')
    def scan_reminders(self):
        with LOCK:
            if PAUSE_REQUESTED.is_set() or self.setting('suspended'): return
            ids=[r['id'] for r in self.rows('SELECT id FROM accounts WHERE paused=0')]
        for aid in ids:
            if PAUSE_REQUESTED.is_set(): break
            with LOCK:
                try: self.return_reminders(aid)
                except Exception: pass
    def return_reminders(self,aid):
        a=self.account(aid)
        with Mail(a) as m:
            try: source_validity=m.select(a['remind_folder'])
            except Problem: return
            for uid,_,raw in m.with_header(a['remind_folder'],'X-Macos-Native-Remind-At'):
                if PAUSE_REQUESTED.is_set(): break
                msg=parse(raw); at=header_time(msg,'X-Macos-Native-Remind-At')
                back_values=msg.get_all('X-Macos-Native-Remind-Back',[])
                mid=str(msg.get('Message-ID',''))
                if at is None or at>now()*1000 or len(back_values)!=1 or not mid: continue
                encoded=str(back_values[0]).strip()
                if not encoded.isascii() or '%' in re.sub(r'%[0-9A-Fa-f]{2}','',encoded): continue
                try: back=unquote(encoded,errors='strict')
                except UnicodeError: continue
                if not back or any(c in back for c in '\r\n\0'): continue
                if back in (a['drafts'],a['sent'],'Scheduled',a['remind_folder']): continue
                if self.rows('SELECT status FROM reminders WHERE account=? AND mid=? AND at=?',(aid,mid,at)): continue
                self.db.execute("INSERT INTO reminders(account,mid,at,status) VALUES(?,?,?,'staging')",(aid,mid,at))
                try:
                    if m.find(back,'Message-ID',mid,scan_all=True): raise Ambiguous('Matching message already in return folder')
                    restored=reminder_content(raw)
                    m.append(back,restored)
                    copies=m.find(back,'Message-ID',mid,scan_all=True)
                    if len(copies)!=1: raise Ambiguous('Returned copy missing or duplicated')
                    check_stored(restored,copies[0][1])
                    if parse(copies[0][1]).get_all('X-Macos-Native-Remind-At') or parse(copies[0][1]).get_all('X-Macos-Native-Remind-Back'): raise Ambiguous('Reminder headers remained on returned copy')
                    m.select(back); m.mark_unread(copies[0][0])
                    if m.select(a['remind_folder'])!=source_validity: raise Ambiguous('Remind Me mailbox changed during return')
                    if m.fetch_in(a['remind_folder'],uid)!=raw: raise Ambiguous('Reminder changed during return')
                    m.delete_in(a['remind_folder'],uid)
                    self.db.execute("UPDATE reminders SET status='returned',note='Returned unread' WHERE account=? AND mid=? AND at=?",(aid,mid,at))
                    self.prune_history()
                except Exception as e:
                    self.db.execute("UPDATE reminders SET status='attention',note=? WHERE account=? AND mid=? AND at=?",(str(e)[:160],aid,mid,at))
    def release(self,id,note):
        # Free Message-ID so a cancelled message can be scheduled again.
        self.db.execute("UPDATE jobs SET status='cancelled',note=?,mid='cancelled:'||id||':'||mid,client_key=NULL WHERE id=?",(note,id))
        self.prune_history()
