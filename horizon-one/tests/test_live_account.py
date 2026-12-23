import base64,io,json,unittest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from horizon.live_account import headers,probe,AccountProbe,BALANCES,HOST
class ProbeTests(unittest.TestCase):
    def test_signature_and_read_only_path(self):
        key=Ed25519PrivateKey.generate();secret=base64.b64encode(key.private_bytes_raw()).decode()
        h=headers("test-id",secret,"GET",BALANCES,1234.)
        key.public_key().verify(base64.b64decode(h["X-PM-Signature"]),b"1234000GET/v1/account/balances")
        for method,path in (("POST",BALANCES),("GET","/v1/orders")):
            with self.assertRaises(ValueError):headers("test-id",secret,method,path,1234.)
    def test_verified_status_no_sensitive_data(self):
        key=Ed25519PrivateKey.generate()
        env={"POLYMARKET_US_KEY_ID":"fake","POLYMARKET_US_SECRET_KEY":base64.b64encode(key.private_bytes_raw()).decode()}
        calls=[]
        def fake(req,timeout):
            calls.append(req);return io.BytesIO(json.dumps({"balances":[{"currency":"USD","buyingPower":123.4}],"private":"do not expose"}).encode())
        self.assertEqual(probe(env,fake,lambda:1234),{"state":"connected_read_only","checked_at":1234})
        self.assertEqual(calls[0].get_method(),"GET");self.assertEqual(calls[0].full_url,HOST+BALANCES)
        self.assertEqual(probe({},fake)["state"],"not_configured")
        self.assertEqual(probe(env,lambda *a,**k:io.BytesIO(b"{}"))["state"],"unverified")
        self.assertFalse(AccountProbe().snapshot()["execution_available"])

class CredentialCompatibilityTests(unittest.TestCase):
    def test_old_adapter_copied_characters_and_missing_padding(self):
        from horizon.live_account import auth_headers
        from horizon.live_execution import Venue
        # Deterministic test key, not any real secret. Its Base64 includes A.
        key=Ed25519PrivateKey.from_private_bytes(bytes(32))
        clean=base64.b64encode(bytes(32)).decode()
        copied=clean.replace("A","А").rstrip("=")
        copied=" ".join(copied[i:i+8] for i in range(0,len(copied),8))
        h=auth_headers("fake - id",copied,"GET",BALANCES,1234)
        self.assertEqual(h["X-PM-Access-Key"],"fake-id")
        key.public_key().verify(base64.b64decode(h["X-PM-Signature"]),b"1234000GET/v1/account/balances")
        def transport(req,timeout):
            self.assertEqual(req.get_method(),"GET")
            h={k.lower():v for k,v in req.header_items()}
            key.public_key().verify(base64.b64decode(h["x-pm-signature"]),(h["x-pm-timestamp"]+"GET"+BALANCES).encode())
            return io.BytesIO(b'{"balances":[]}')
        venue=Venue({"POLYMARKET_US_KEY_ID":"fake - id","POLYMARKET_US_SECRET_KEY":copied},transport)
        self.assertEqual(venue.request("GET",BALANCES),{"balances":[]})
    def test_invalid_secret_fails_before_network_and_message_redacts(self):
        from horizon.live_execution import Venue,safe_failure
        from horizon.live_account import CredentialFormatError
        for value in ("", "not valid !",base64.b64encode(bytes(31)).decode()):
            v=Venue({"POLYMARKET_US_KEY_ID":"fake","POLYMARKET_US_SECRET_KEY":value},lambda *_a,**_kw:self.fail("Must not contact network"))
            with self.assertRaises(CredentialFormatError) as e:v.request("GET",BALANCES)
            self.assertIn("secret key",safe_failure(e.exception))


class SnapshotPoolTest(unittest.TestCase):
    def test_fresh_parallel_reads_reuse_threads_not_balances(self):
        from horizon.live_execution import Venue
        from horizon.live_account import BALANCES
        v=Venue({})
        counts={}
        def request(method,path):
            counts[path]=counts.get(path,0)+1
            if path==BALANCES:return {'balances':[{'currency':'USD','buyingPower':counts[path]}]}
            if path.endswith('positions'):return {'eof':True,'positions':{}}
            return {'orders':[]}
        v.request=request
        try:
            self.assertEqual(v.snapshot()[0],1)
            pool=v._pool
            self.assertEqual(v.snapshot()[0],2)
            self.assertIs(v._pool,pool)
            self.assertEqual(list(counts.values()),[2,2,2])
        finally:v.close()
