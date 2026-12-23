"""Fixtures are captured public, read-only US API responses, NOT synthetic fills."""
import unittest,json
from pathlib import Path
from horizon.feeds import parse_market,validate_settlement,epoch,parse_reference_history
ROOT=Path(__file__).with_name("fixtures")
def read(name):return json.loads((ROOT/(name+".json")).read_text())
class RealResponseTests(unittest.TestCase):
    def test_hourly_identifies_y_yes_up(self):
        m=read("active_market")["market"]
        t=epoch(m["assetPriceTerms"]["windowStart"])+30
        c=parse_market(m,t)
        self.assertTrue(c.long_up)
        self.assertTrue(c.slug.startswith("cpc-btc-updown-1h-"))
    def test_live_expired_settlement_matches_official_underlying(self):
        m=read("expired_market");b=read("expired_book");d=read("expired_settlement")
        t=epoch(m["market"]["assetPriceTerms"]["windowEnd"])+7200
        c=parse_market(m["market"],t,require_open=False)
        self.assertEqual(validate_settlement(c,t,d,b,m),1)
        d["settlement"]=0
        with self.assertRaises(ValueError):validate_settlement(c,t,d,b,m)
    def test_reference_history_is_not_raw_settlement_samples(self):
        m=read("expired_market")["market"]["assetPriceTerms"]
        end=int(epoch(m["windowEnd"]))
        rows=parse_reference_history(read("expired_index_history"),end-60,end)
        self.assertEqual(len(rows),60)
        self.assertTrue(all(r["tickCount"]==60 for r in rows))
        self.assertAlmostEqual(rows[-1]["close"],float(m["settlementPrice"]["value"]))
        self.assertNotAlmostEqual(sum(r["close"] for r in rows)/60,float(m["settlementPrice"]["value"]),places=2)
    def test_side_inference_requires_explicit_terms(self):
        m=read("active_market")["market"];t=epoch(m["assetPriceTerms"]["windowStart"])+30
        m["description"]="Yes wins sometimes."
        with self.assertRaises(ValueError):parse_market(m,t)
if __name__=="__main__":unittest.main()

