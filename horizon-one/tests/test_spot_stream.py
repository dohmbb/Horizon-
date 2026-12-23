import unittest,json
from datetime import datetime,timezone
from decimal import Decimal
from horizon.spot_stream import Decoder,checksum,change

T=1797675000
def stamp(t=T):return datetime.fromtimestamp(t,timezone.utc).isoformat()
class SpotTests(unittest.TestCase):
    def test_coinbase_snapshot_delta_remove(self):
        d=Decoder("Coinbase")
        m={"type":"snapshot","product_id":"BTC-USD","bids":[["100","1"],["99","2"]],"asks":[["101","3"],["102","4"]]}
        self.assertIsNone(d.parse(m,T))
        b=d.parse({"type":"l2update","product_id":"BTC-USD","time":stamp(),"changes":[["buy","100","0"],["sell","101","5"]]},T+.1)
        self.assertEqual(b.bids,[(99.,2.)]);self.assertEqual(b.asks[0],(101.,5.));self.assertTrue(b.fresh(T+.2))
        self.assertIsNone(d.parse({"type":"heartbeat","time":stamp(T+2)},T+2))
        self.assertFalse(b.fresh(T+9))
    def test_coinbase_delta_without_snapshot(self):
        with self.assertRaises(ValueError):Decoder("Coinbase").parse({"type":"l2update","product_id":"BTC-USD","time":stamp(),"changes":[]},T)
    def test_kraken_checksum_decimal(self):
        # Independent CRC value calculated from literal concatenation.
        import zlib
        d=Decoder("Kraken")
        row={"symbol":"BTC/USD","bids":[{"price":Decimal("100.10"),"qty":Decimal("0.020000")}],"asks":[{"price":Decimal("100.20"),"qty":Decimal("1.100000")}],"timestamp":stamp()}
        row["checksum"]=zlib.crc32(b"1002011000001001020000")&0xffffffff
        b=d.parse({"channel":"book","type":"snapshot","data":[row]},T+.1)
        self.assertTrue(b.valid());self.assertEqual(b.source,"stream")
        with self.assertRaises(ValueError):d.parse({"channel":"book","type":"update","data":[{**row,"checksum":0}]},T+.2)
    def test_kraken_bad_update_before_snapshot(self):
        with self.assertRaises(ValueError):Decoder("Kraken").parse({"channel":"book","type":"update","data":[{"symbol":"BTC/USD"}]},T)
    def test_bitstamp_snapshot_replaces(self):
        d=Decoder("Bitstamp")
        def m(t,bids,asks):return {"event":"data","channel":"order_book_btcusd","data":{"microtimestamp":str(int(t*1e6)),"bids":bids,"asks":asks}}
        x=d.parse(m(T,[["100","2"],["99","1"]],[["101","1"]]),T+.1)
        x=d.parse(m(T+1,[["98","2"]],[["101","1"]]),T+1.1)
        self.assertEqual(x.bids,[(98.,2.)])
        with self.assertRaises(ValueError):d.parse(m(T,[["98","2"]],[["101","1"]]),T+1.2)
    def test_stale_and_wrong_market(self):
        d=Decoder("Bitstamp")
        data={"microtimestamp":str(T*1000000),"bids":[["100","1"]],"asks":[["101","1"]]}
        self.assertIsNone(d.parse({"event":"data","channel":"order_book_ethusd","data":data},T))
        with self.assertRaises(ValueError):d.parse({"event":"data","channel":"order_book_btcusd","data":data},T+4)
    def test_bad_level(self):
        for p,q in [("nan","2"),("100","-1"),("0","1")]:
            with self.assertRaises(ValueError):change({},p,q)

