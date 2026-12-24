import copy,json,unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from horizon.feeds import discover,parse_market,epoch,DiscoveryUnavailable,discovery_interval

class DiscoveryReliability(unittest.TestCase):
    def setUp(self):
        self.m=json.loads((Path(__file__).parent/'fixtures/active_market.json').read_text())['market']
        self.t=epoch(self.m['assetPriceTerms']['windowStart'])+10
    def test_hourly_display_alias_not_contract_identity(self):
        self.m['assetPriceTerms']['horizon']='hourly'
        self.assertEqual(parse_market(self.m,self.t,expected_duration=3600).end-self.t,3590)
    def test_listing_recovers_when_slug_and_event_endpoints_unavailable(self):
        wrong=copy.deepcopy(self.m)
        wrong['assetPriceTerms']['windowEnd']=wrong['assetPriceTerms']['windowStart']
        def fake(url):
            if '/markets?' in url:return {'markets':[wrong,self.m]},self.t,.1
            raise HTTPError(url,404,'not found',None,None)
        with patch('horizon.feeds.get',side_effect=fake):
            self.assertEqual(discover(self.t).slug,self.m['slug'])
    def test_event_metadata_fallback(self):
        def fake(url):
            if '/events/' in url:return {'event':{'markets':[self.m]}},self.t,.1
            raise HTTPError(url,404,'not found',None,None)
        with patch('horizon.feeds.get',side_effect=fake):
            self.assertEqual(discover(self.t).slug,self.m['slug'])
    def test_pending_strike_never_guessed_and_retries(self):
        self.m['assetPriceTerms']['priceToBeat']=None
        with patch('horizon.feeds.get',return_value=({'market':self.m},self.t,.1)) as get:
            with self.assertRaisesRegex(DiscoveryUnavailable,'price to beat pending'):discover(self.t)
            self.assertEqual(get.call_count,1)
        self.assertEqual(discovery_interval(self.t,3600),2)
        self.assertEqual(discovery_interval(self.t+60,3600),15)
    def test_safe_failure_does_not_leak_response_text(self):
        with patch('horizon.feeds.get',side_effect=RuntimeError('SECRET')):
            with self.assertRaises(DiscoveryUnavailable) as ex:discover(self.t)
            self.assertIn('canonical: RuntimeError',str(ex.exception))
            self.assertNotIn('SECRET',str(ex.exception))
