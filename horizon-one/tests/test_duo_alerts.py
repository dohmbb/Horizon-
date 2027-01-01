import base64,json,os,struct,tempfile,unittest
from unittest.mock import patch
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec,utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from horizon.duo_alerts import *

def result(start,status="lost",resolved_at=10000):
    return dict(start=start,status=status,resolved_at=resolved_at)

def sample():
    key=ec.generate_private_key(ec.SECP256R1());auth=os.urandom(16)
    return key,auth,{"endpoint":"https://web.push.apple.com/test","keys":{"p256dh":b64(public_key(key)),"auth":b64(auth)}}

class WatchAlerts(unittest.TestCase):
    def test_streak_uses_only_official_adjacent_second_loss(self):
        def detect(*rows,pending=None):return second_loss({"recent":list(rows),"pending":pending or {}})
        self.assertIsNone(detect(result(900)))
        self.assertEqual(detect(result(900),result(1800))["start"],1800)
        self.assertIsNone(detect(result(900),result(1800),result(2700)))
        self.assertIsNone(detect(result(900),result(2700)))
        self.assertIsNone(detect(result(900),result(1800,"locked")))
        self.assertIsNone(detect(result(900),result(1800),pending={"old":{"start":0}}))
        self.assertEqual(detect(result(900,"won"),result(1800),result(2700))["start"],2700)
    def test_crypto_roundtrip_and_vapid(self):
        key,auth,sub=sample()
        payload={"title":"TEST","body":"No real result"}
        enc=encrypt_payload(sub,payload)
        salt=enc[:16];rs,n=struct.unpack(">IB",enc[16:21]);ep=enc[21:21+n]
        self.assertEqual(rs,4096)
        peer=ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(),ep)
        shared=key.exchange(ec.ECDH(),peer)
        def derive(ikm,salt,info,n):return HKDF(algorithm=hashes.SHA256(),length=n,salt=salt,info=info).derive(ikm)
        ikm=derive(shared,auth,b"WebPush: info\0"+public_key(key)+ep,32)
        cek=derive(ikm,salt,b"Content-Encoding: aes128gcm\0",16)
        nonce=derive(ikm,salt,b"Content-Encoding: nonce\0",12)
        self.assertEqual(json.loads(AESGCM(cek).decrypt(nonce,enc[21+n:],None)[:-1]),payload)
        header=vapid_header(key,sub["endpoint"],"https://horizon.example",now=10000)
        token=header.split("t=")[1].split(",")[0];h,c,s=token.split(".")
        claims=json.loads(unb64(c));self.assertEqual(claims["aud"],"https://web.push.apple.com");self.assertEqual(claims["exp"],13600)
        raw=unb64(s);key.public_key().verify(utils.encode_dss_signature(int.from_bytes(raw[:32],"big"),int.from_bytes(raw[32:],"big")),(h+"."+c).encode(),ec.ECDSA(hashes.SHA256()))
    def test_destination_restricted(self):
        _,_,sub=sample()
        for endpoint in ["http://web.push.apple.com/a","https://localhost/a","https://web.push.apple.com.evil.com/a","https://web.push.apple.com:443/a","https://x@web.push.apple.com/a"]:
            with self.assertRaises(ValueError):validate_subscription({**sub,"endpoint":endpoint})
        self.assertEqual(validate_subscription(sub),sub)
    def test_test_is_read_only_and_streak_dedupes_after_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,{"LIVE_RUNNER_PASSCODE":"owner"}):
            store=AlertStore(directory+"/ledger",None);now=[10000];sent=[];opening={"recent":[]}
            sender=lambda state,msg,origin:sent.append(msg)
            service=Alerts(store,lambda:opening,sender,lambda:now[0])
            _,_,sub=sample();origin="https://horizon.example"
            self.assertEqual(service.update({"action":"enable","passcode":"wrong","subscription":sub},origin)[0],403)
            self.assertEqual(service.update({"action":"enable","passcode":"owner","subscription":sub},origin)[0],200)
            before=store.load()
            self.assertEqual(service.update({"action":"test","passcode":"owner"},origin)[0],200)
            self.assertEqual(before,store.load())
            self.assertIn("TEST ONLY",sent[-1]["body"]);self.assertEqual(opening,{"recent":[]})
            self.assertEqual(service.update({"action":"test","passcode":"owner"},origin)[0],429)
            now[0]+=20;opening["recent"]=[result(8100,resolved_at=9100),result(9000,resolved_at=10020)]
            service.check(origin);service.check(origin)
            self.assertEqual(len(sent),2);self.assertIn("confirmed",sent[-1]["body"])
            restarted=Alerts(store,lambda:opening,sender,lambda:now[0]);restarted.check(origin)
            self.assertEqual(len(sent),2)
            self.assertEqual(restarted.update({"action":"disable","passcode":"owner"},origin)[0],200)
            self.assertFalse(store.load()["subscription"])
