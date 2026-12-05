from scheduler import *
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import logging
import socket
STORE=Store()
HTML=Path(__file__).with_name('index.html').read_bytes()
MAX_DEVICE_BODY=48*1024*1024
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self,status,body,typ='application/json'):
        data=json.dumps(body).encode() if typ=='application/json' else body
        self.send_response(status); self.send_header('Content-Type',typ); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('X-Frame-Options','DENY'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def from_umbrel_proxy(self):
        proxy_host = os.getenv('UMBREL_PROXY_HOST')
        if not proxy_host:
            return False
        try:
            _, _, addresses = socket.gethostbyname_ex(proxy_host)
        except OSError:
            return False
        # Trust the Docker peer, not headers supplied by the request.
        return self.client_address[0] in addresses

    def route(self):
        path=urlparse(self.path).path
        access_mode = os.getenv('ACCESS_MODE', 'local')
        if access_mode == 'local':
            host=self.headers.get('Host','').lower().split(':')[0]
            if host not in ('localhost','127.0.0.1'): return self.reply(403,{'error':'Local access only'})
        elif access_mode == 'proxy':
            if self.command == 'GET' and path == '/health' and self.client_address[0] == '127.0.0.1':
                return self.reply(200, {'ok': True})
            if not self.from_umbrel_proxy():
                return self.reply(403, {'error': 'Open Scheduled through Umbrel'})
        else:
            return self.reply(503, {'error': 'Invalid access mode'})
        if self.command=='GET' and path=='/': return self.reply(200,HTML,'text/html; charset=utf-8')
        if self.command=='GET' and path=='/health': return self.reply(200,{'ok':True})
        if path.startswith('/device/v1/'): return self.device_route(path)
        # Umbrel authenticates all traffic at app_proxy; the backend is not published.
        # Standalone is loopback-only (local trusted users). Require a non-simple
        # same-origin browser request for API access, no CORS support.
        if self.headers.get('X-Scheduled-Request')!='1': return self.reply(403,{'error':'Open Scheduled through Umbrel or the local dashboard.'})
        if self.headers.get('Sec-Fetch-Site') not in (None,'same-origin'): return self.reply(403,{'error':'Cross-origin request rejected'})
        if self.command=='POST':
            if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json': return self.reply(415,{'error':'JSON required'})
            origin=self.headers.get('Origin','')
            host=self.headers.get('Host','')
            allowed=os.getenv('PUBLIC_ORIGIN','').rstrip('/')
            if not origin or (origin!=allowed and origin not in ('http://'+host,'https://'+host)):
                return self.reply(403,{'error':'Origin not allowed; check proxy configuration'})
        p={}
        if self.command=='POST':
            length=int(self.headers.get('Content-Length','0'))
            if length>65536: return self.reply(413,{'error':'Too large'})
            p=json.loads(self.rfile.read(length) or b'{}')
        if self.command=='POST' and path=='/api/settings' and p.get('key')=='suspended' and p.get('value') is True: PAUSE_REQUESTED.set()
        with LOCK:
            if path=='/api/status' and self.command=='GET': result={'accounts':STORE.accounts(),'jobs':STORE.rows('SELECT * FROM jobs ORDER BY due DESC'),'suspended':STORE.setting('suspended'),'live':STORE.setting('live')}
            elif self.command=='POST' and path=='/api/account/test': result=STORE.test_account(p)
            elif self.command=='POST' and path=='/api/account': result={'id':STORE.save_account(p)}
            elif self.command=='POST' and path=='/api/account/pause': STORE.db.execute('UPDATE accounts SET paused=? WHERE id=?',(int(bool(p['paused'])),p['id'])); result={'ok':True}
            elif self.command=='POST' and path=='/api/drafts': result=STORE.drafts(p['account'])
            elif self.command=='POST' and path=='/api/schedule': result={'id':STORE.schedule(p['account'],int(p['uid']),int(p['validity']),int(p['due']),p['hash'])}
            elif path=='/api/devices' and self.command=='GET': result=STORE.devices()
            elif self.command=='POST' and path=='/api/devices/pair': result={'token':STORE.pair(p.get('name'))}
            elif self.command=='POST' and path=='/api/devices/revoke': STORE.revoke(p['id']); result={'ok':True}
            elif self.command=='POST' and path=='/api/action': STORE.action(p['id'],p['action'],p.get('due')); result={'ok':True}
            elif self.command=='POST' and path=='/api/settings':
                k=p['key']; v=p['value']
                if k not in ('suspended','live') or not isinstance(v,bool): raise Problem('Invalid setting')
                if k=='live' and v and p.get('confirm')!='ENABLE LIVE SMTP': raise Problem('Explicit confirmation required')
                STORE.db.execute('UPDATE settings SET v=? WHERE k=?',(int(v),k));
                if k=='suspended' and not v: PAUSE_REQUESTED.clear()
                result={'ok':True}
            else: return self.reply(404,{'error':'Not found'})
        self.reply(200,result)
    def device_route(self,path):
        # Bearer-authenticated API for the Apple Mail extension. Umbrel's app_proxy
        # whitelists /device/v1/* only; the pairing token is the sole credential here.
        auth=self.headers.get('Authorization','')
        with LOCK: device=STORE.device(auth[7:].strip()) if auth.startswith('Bearer ') else None
        if not device: return self.reply(401,{'error':'Pairing code rejected. Pair Apple Mail again from the Scheduled dashboard.'})
        p={}
        if self.command=='POST':
            if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json': return self.reply(415,{'error':'JSON required'})
            length=int(self.headers.get('Content-Length','0'))
            if length>MAX_DEVICE_BODY: return self.reply(413,{'error':'Message too large for Scheduled (limit about 35 MB)'})
            p=json.loads(self.rfile.read(length) or b'{}')
        with LOCK:
            if self.command=='GET' and path=='/device/v1/status': result={'accounts':[{k:a.get(k) for k in ('id','name','email','aliases','paused')} for a in STORE.accounts()],'suspended':STORE.setting('suspended'),'live':STORE.setting('live')}
            elif self.command=='POST' and path=='/device/v1/schedule': result=STORE.ingest(p)
            elif self.command=='POST' and path=='/device/v1/job': result=STORE.device_job(str(p['id']))
            elif self.command=='POST' and path=='/device/v1/cancel': STORE.discard(str(p['id'])); result={'ok':True}
            else: return self.reply(404,{'error':'Not found'})
        self.reply(200,result)
    def handle_request(self):
        try: self.route()
        except Problem as e: self.reply(400,{'error':str(e)})
        except Exception: self.reply(400,{'error':'Operation failed. Check settings, network and mailbox state.'})
    do_GET=handle_request; do_POST=handle_request

def loop():
    last_reconcile=0; last_drafts=0
    while True:
        try:
            if time.monotonic()-last_reconcile>=60:
                STORE.reconcile_pending(); last_reconcile=time.monotonic()
            STORE.tick()
            if time.monotonic()-last_drafts>=30:
                STORE.scan_drafts(); last_drafts=time.monotonic()
        except Exception: logging.warning('Scheduler cycle failed; no blind retry')
        time.sleep(15)
if __name__=='__main__':
    threading.Thread(target=loop,daemon=True).start()
    ThreadingHTTPServer((os.getenv('BIND_HOST','127.0.0.1'),int(os.getenv('PORT','47821'))),Handler).serve_forever()
