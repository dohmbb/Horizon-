"""Isolated, owner-controlled opening result web push. Never writes model or trade state."""
import base64, copy, hmac, json, os, sqlite3, struct, threading, time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")

def unb64(data):
    if not isinstance(data,str) or len(data)>512:raise ValueError("Invalid key")
    return base64.b64decode(data+"="*(-len(data)%4),altchars=b"-_",validate=True)

def public_key(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)

def private_key(raw):
    return ec.derive_private_key(int.from_bytes(unb64(raw),"big"),ec.SECP256R1())

def new_state():
    key=ec.generate_private_key(ec.SECP256R1())
    return dict(key=b64(key.private_numbers().private_value.to_bytes(32,"big")),subscription=None,enabled_at=0,last_alert=0)

def validate_subscription(sub):
    if not isinstance(sub,dict):raise ValueError("Invalid subscription")
    endpoint=sub.get("endpoint")
    if not isinstance(endpoint,str) or not 0<len(endpoint)<=2048:raise ValueError("Invalid endpoint")
    u=urlsplit(endpoint);host=u.hostname or ""
    # This feature is for Apple devices. No arbitrary destinations, credentials, redirects, or ports.
    if (u.scheme!="https" or not (host=="push.apple.com" or host.endswith(".push.apple.com"))
            or u.netloc!=host or not u.path or u.fragment):raise ValueError("Apple web push subscription required")
    keys=sub.get("keys") or {}
    p=unb64(keys.get("p256dh"));auth=unb64(keys.get("auth"))
    if len(p)!=65 or len(auth)!=16:raise ValueError("Invalid subscription keys")
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(),p)
    return dict(endpoint=endpoint,keys=dict(p256dh=b64(p),auth=b64(auth)))

def encrypt_payload(sub,payload):
    """RFC 8291 aes128gcm, one final record (short notification payloads only)."""
    ua=unb64(sub["keys"]["p256dh"]);auth=unb64(sub["keys"]["auth"])
    peer=ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(),ua)
    ephemeral=ec.generate_private_key(ec.SECP256R1());ep=public_key(ephemeral)
    secret=ephemeral.exchange(ec.ECDH(),peer)
    def derive(ikm,salt,info,n):
        return HKDF(algorithm=hashes.SHA256(),length=n,salt=salt,info=info).derive(ikm)
    ikm=derive(secret,auth,b"WebPush: info\x00"+ua+ep,32)
    salt=os.urandom(16)
    key=derive(ikm,salt,b"Content-Encoding: aes128gcm\x00",16)
    nonce=derive(ikm,salt,b"Content-Encoding: nonce\x00",12)
    plain=json.dumps(payload,separators=(",",":")).encode()+b"\x02"
    if len(plain)+16>4096:raise ValueError("Push payload too large")
    return salt+struct.pack(">IB",4096,len(ep))+ep+AESGCM(key).encrypt(nonce,plain,None)

def vapid_header(key,endpoint,subject,now=None):
    u=urlsplit(endpoint);now=time.time() if now is None else now
    head=b64(b'{"typ":"JWT","alg":"ES256"}')
    claims=b64(json.dumps(dict(aud=u.scheme+"://"+u.netloc,exp=int(now)+3600,sub=subject),separators=(",",":")).encode())
    signed=(head+"."+claims).encode()
    r,s=utils.decode_dss_signature(key.sign(signed,ec.ECDSA(hashes.SHA256())))
    token=signed.decode()+"."+b64(r.to_bytes(32,"big")+s.to_bytes(32,"big"))
    return "vapid t="+token+", k="+b64(public_key(key))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def deliver(state,payload,subject):
    sub=validate_subscription(state["subscription"]);endpoint=sub["endpoint"]
    req=Request(endpoint,data=encrypt_payload(sub,payload),method="POST",headers={
        "Content-Encoding":"aes128gcm","Content-Type":"application/octet-stream","TTL":"60","Urgency":"high",
        "Authorization":vapid_header(private_key(state["key"]),endpoint,subject)})
    with build_opener(NoRedirect()).open(req,timeout=8) as res:
        if not 200<=res.status<300:raise RuntimeError("Push rejected")
        return res.status

def second_loss(opening):
    """Only a new, officially resolved second loss in adjacent 15-minute windows."""
    recent=sorted((r for r in opening.get("recent",[]) if r.get("status") in ("won","lost")),key=lambda r:r["start"])
    if len(recent)<2:return None
    a,b=recent[-2:]
    if a["status"]!="lost" or b["status"]!="lost" or b["start"]-a["start"]!=900:return None
    if len(recent)>=3 and recent[-3]["status"]=="lost" and a["start"]-recent[-3]["start"]==900:return None
    # An unresolved preceding opening may be part of the streak: wait until its official result.
    if any(r.get("start")==a["start"]-900 for r in opening.get("pending",{}).values()):return None
    return b

class AlertStore:
    """Single dedicated row, separate from all market and ledger tables."""
    def __init__(self,path,pg):self.path=path+".duo-alerts";self.pg=pg
    def connect(self):
        if self.pg:
            import psycopg
            return psycopg.connect(self.pg,connect_timeout=4,options="-c statement_timeout=5000")
        return sqlite3.connect(self.path,timeout=4)
    def load(self):
        conn=self.connect()
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS duo_watch_alerts (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
                mark="%s" if self.pg else "?"
                conn.execute("INSERT INTO duo_watch_alerts (id,payload) VALUES (1,"+mark+") ON CONFLICT (id) DO NOTHING",(json.dumps(new_state()),))
                return json.loads(conn.execute("SELECT payload FROM duo_watch_alerts WHERE id=1").fetchone()[0])
        finally:conn.close()
    def save(self,state):
        conn=self.connect()
        try:
            with conn:
                mark="%s" if self.pg else "?"
                conn.execute("UPDATE duo_watch_alerts SET payload="+mark+" WHERE id=1",(json.dumps(state),))
        finally:conn.close()

class Alerts:
    def __init__(self,store,snapshot,sender=deliver,clock=time.time):
        self.store=store;self.snapshot=snapshot;self.sender=sender;self.clock=clock
        self.lock=threading.Lock();self.state=None;self.last_test=0;self.last_error=None;self.auth_failures=[]
    def ready(self):
        if self.state is None:self.state=self.store.load()
    def status(self):
        with self.lock:
            self.ready()
            return {"public_key":b64(public_key(private_key(self.state["key"]))),"enabled":bool(self.state["subscription"]),
                    "last_error":self.last_error}
    def owner(self,passcode):
        secret=os.getenv("LIVE_RUNNER_PASSCODE","")
        return bool(secret and isinstance(passcode,str) and len(passcode)<=256 and hmac.compare_digest(secret.encode(),passcode.encode()))
    def update(self,body,origin):
        action=body.get("action")
        with self.lock:
            now=self.clock()
            self.auth_failures=[t for t in self.auth_failures if now-t<60]
            if len(self.auth_failures)>=8:return 429,{"error":"Too many attempts; wait a minute"}
            if not self.owner(body.get("passcode")):
                self.auth_failures.append(now)
                return 403,{"error":"Incorrect owner passcode"}
            self.auth_failures=[]
            self.ready()
            if action=="enable":
                sub=validate_subscription(body.get("subscription"))
                next_state={**self.state,"subscription":sub,"enabled_at":self.clock(),"last_alert":0}
                self.store.save(next_state);self.state=next_state;self.last_error=None
                return 200,{"enabled":True}
            if action=="disable":
                next_state={**self.state,"subscription":None}
                self.store.save(next_state);self.state=next_state;self.last_error=None
                return 200,{"enabled":False}
            if action!="test":return 400,{"error":"Unknown action"}
            if not self.state["subscription"]:return 409,{"error":"Enable alerts on your iPhone first"}
            now=self.clock()
            if now-self.last_test<10:return 429,{"error":"Wait 10 seconds between test alerts"}
            self.last_test=now;state=copy.deepcopy(self.state)
        # The test only delivers a clearly marked message; nothing in ledger or streak state changes.
        try:
            self.sender(state,{"title":"HORIZON DUO — TEST","body":"2 consecutive losses (TEST ONLY — no real result).","tag":"duo-test"},origin)
            return 200,{"sent":True,"message":"Push service accepted the test. Check iPhone and watch."}
        except Exception:
            return 502,{"error":"Push delivery failed. Re-enable alerts on the iPhone and retry."}
    def check(self,origin):
        result=second_loss(self.snapshot() or {})
        if result is None:return
        with self.lock:
            self.ready()
            if not self.state["subscription"]:return
            start=result["start"];now=self.clock();resolved=result.get("resolved_at",0)
            if not (self.state["enabled_at"]<=resolved<=now and now-resolved<=120 and start>self.state["last_alert"]):return
            # Persist claim before network I/O: avoid duplicate alerts after restarts.
            next_state={**self.state,"last_alert":start}
            self.store.save(next_state);self.state=next_state;state=copy.deepcopy(self.state)
        try:
            self.sender(state,{"title":"HORIZON DUO","body":"Entry model: 2 consecutive confirmed losses.","tag":"duo-loss-"+str(start)},origin)
            self.last_error=None
        except Exception:
            self.last_error="An automatic push failed. Use Send Test Notification to check delivery."
    def run(self,origin):
        while True:
            try:self.check(origin)
            except Exception:pass  # Alert subsystem must never stop or delay market workers.
            time.sleep(2)
