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

class OfficialSDKTests(unittest.TestCase):
    def test_signatures_identical_for_both_secret_lengths(self):
        from unittest.mock import patch
        from horizon.live_account import auth_headers
        from polymarket_us.auth import create_auth_headers
        for n in (32,64):
            secret=base64.b64encode(bytes(range(n))).decode()
            for method,path in (("GET",BALANCES),("GET","/v1/ws/markets"),("GET","/v1/portfolio/positions"),("POST","/v1/orders")):
                with patch("polymarket_us.auth.time.time",return_value=1234.5):
                    sdk=create_auth_headers("test-id",secret,method,path)
                raw=auth_headers("test-id",secret,method,path,1234.5)
                self.assertEqual({k:raw[k] for k in sdk},sdk)

    def test_official_sdk_account_probe_read_only_and_auth_failure(self):
        import httpx
        from unittest.mock import patch
        from horizon.live_account import sdk_client
        env={"POLYMARKET_US_KEY_ID":"test-id","POLYMARKET_US_SECRET_KEY":base64.b64encode(bytes(32)).decode()}
        for status in (200,401):
            client=sdk_client(env);client._http.close()
            def handle(req):
                self.assertEqual(req.method,"GET");self.assertEqual(req.url.path,BALANCES)
                self.assertEqual(req.headers["X-PM-Access-Key"],"test-id")
                return httpx.Response(status,json={"balances":[{"currency":"USD","buyingPower":99}]} if status==200 else {"message":"private response"})
            client._http=httpx.Client(transport=httpx.MockTransport(handle))
            with patch("horizon.live_account.sdk_client",return_value=client):
                result=probe(env)
            self.assertEqual(result["state"],"connected_read_only" if status==200 else "unverified")
            if status==401:self.assertEqual(result["reason"],"Official SDK balance request HTTP 401")
            self.assertNotIn("private response",str(result));self.assertNotIn("99",str(result.get("reason","")))

    def test_venue_default_get_uses_sdk_and_never_retries(self):
        from unittest.mock import patch
        from horizon.live_execution import Venue,safe_failure
        import httpx
        from polymarket_us.errors import APIStatusError
        from horizon.live_account import sdk_client
        env={"POLYMARKET_US_KEY_ID":"test-id","POLYMARKET_US_SECRET_KEY":base64.b64encode(bytes(32)).decode()}
        client=sdk_client(env);client._http.close();calls=[]
        def handle(req):
            calls.append(req);return httpx.Response(401,json={"message":"private response"})
        client._http=httpx.Client(transport=httpx.MockTransport(handle))
        with patch("horizon.live_execution.sdk_client",return_value=client):
            v=Venue(env)
            try:
                with self.assertRaises(APIStatusError) as ctx:v.request("GET",BALANCES)
                self.assertEqual(safe_failure(ctx.exception),"Account API authentication or permission denied (HTTP 401)")
                self.assertEqual(len(calls),1)
                with self.assertRaises(ValueError):v.request("POST","/v1/orders")
            finally:v.close()
