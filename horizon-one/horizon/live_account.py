"""Authenticated account availability probe. GET-only; never sends orders.

Only connection health is exposed; actual balance, credentials, response bodies
and account identifiers never enter the public dashboard payload or logs.
"""
import base64,binascii,json,os,threading,time
from urllib.request import Request,build_opener,HTTPRedirectHandler
from polymarket_us import PolymarketUS
from polymarket_us.errors import APIStatusError, APIConnectionError, APITimeoutError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HOST="https://api.polymarket.us"
BALANCES="/v1/account/balances"
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

class CredentialFormatError(ValueError):
    """A fixed, non-sensitive description of a malformed credential."""

# Preserve the existing TS adapter's copy/paste compatibility, without
# guessing unknown characters or making any change to stored secrets.
HOMOGLYPHS=str.maketrans("АВСЕНКМОРТХ","ABCEHKMOPTX")

def signing_key(secret):
    clean="".join(secret.split()).translate(HOMOGLYPHS)
    if not clean:raise CredentialFormatError("Missing Polymarket US secret key")
    try:
        raw=base64.b64decode(clean+"="*((-len(clean))%4),validate=True)
    except (ValueError,binascii.Error):raise CredentialFormatError("Polymarket US secret key is not valid Base64") from None
    if len(raw) not in (32,64):raise CredentialFormatError("Polymarket US secret key has invalid decoded length")
    return Ed25519PrivateKey.from_private_bytes(raw[:32])

def sdk_client(env,timeout=5):
    key_id="".join(env.get("POLYMARKET_US_KEY_ID","").split())
    if not key_id or not key_id.isascii() or not all(c.isalnum() or c=="-" for c in key_id):
        raise CredentialFormatError("Polymarket US key ID missing or malformed")
    # Normalize only to the same seed already used by the raw signer.
    key=signing_key(env.get("POLYMARKET_US_SECRET_KEY",""))
    secret=base64.b64encode(key.private_bytes_raw()).decode()
    return PolymarketUS(key_id=key_id,secret_key=secret,timeout=timeout,max_retries=0)

def auth_headers(key_id,secret,method,path,now=None):
    key_id="".join(key_id.split())
    if not key_id or not key_id.isascii() or not all(c.isalnum() or c=="-" for c in key_id):
        raise CredentialFormatError("Polymarket US key ID missing or malformed")
    key=signing_key(secret)
    timestamp=str(int((time.time() if now is None else now)*1000))
    signature=base64.b64encode(key.sign((timestamp+method+path).encode())).decode()
    return {"X-PM-Access-Key":key_id,"X-PM-Timestamp":timestamp,
            "X-PM-Signature":signature,"Accept":"application/json","Content-Type":"application/json",
            "Cache-Control":"no-store"}

def headers(key_id,secret,method,path,now=None):
    if (method,path)!=("GET",BALANCES):
        raise ValueError("Read-only balance probe only")
    return auth_headers(key_id,secret,method,path,now)

def probe(env=None,opener=None,clock=time.time):
    env=os.environ if env is None else env
    key_id=env.get("POLYMARKET_US_KEY_ID","")
    secret=env.get("POLYMARKET_US_SECRET_KEY","")
    now=clock()
    if not key_id.strip() or not secret.strip():
        return {"state":"not_configured","checked_at":now}
    try:
        if opener is None:
            # Official SDK read-only check, independent of urllib order path.
            with sdk_client(env,timeout=4) as client:
                payload=client.account.balances()
        else:
            req=Request(HOST+BALANCES,headers=headers(key_id,secret,"GET",BALANCES,now),method="GET")
            with opener(req,timeout=4) as response:
                payload=json.loads(response.read(65537))
        rows=payload.get("balances")
        if not isinstance(rows,list) or not rows or not any(isinstance(row,dict) and
            row.get("currency")=="USD" and "buyingPower" in row for row in rows):
            return {"state":"unverified","checked_at":now}
        return {"state":"connected_read_only","checked_at":now}
    except APIStatusError as ex:
        return {"state":"unverified","checked_at":now,"reason":f"Official SDK balance request HTTP {ex.status_code}"}
    except CredentialFormatError as ex:
        return {"state":"unverified","checked_at":now,"reason":str(ex)}
    except (APIConnectionError,APITimeoutError):
        return {"state":"unverified","checked_at":now,"reason":"Official SDK balance connection failed or timed out"}
    except Exception:
        return {"state":"unverified","checked_at":now}

class AccountProbe:
    def __init__(self,check=probe):
        self.check=check;self.lock=threading.Lock()
        self.last={"state":"checking","checked_at":None}
    def run(self,stop):
        while not stop.is_set():
            try:result=self.check()
            except Exception:result={"state":"unverified","checked_at":time.time()}
            with self.lock:self.last=result
            stop.wait(120)
    def snapshot(self):
        with self.lock:result=dict(self.last,enabled=False,execution_available=False)
        if result["checked_at"] is not None and time.time()-result["checked_at"]>180:
            result["state"]="unverified"
        return result

