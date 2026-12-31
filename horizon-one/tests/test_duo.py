import unittest
from horizon.duo import Estimator, state, tick, resolve, fresh, FastOverlay, arrival_quote, opening_capture, ingest_openings, opening_state, risk_meter
from horizon.feeds import Book, Contract

def book(now,bid=100,ask=101,source="stream",depth=1000):
    return Book([(bid,depth)],[(ask,depth)],now,0.01,now,source)
LAT={"arrival_p50_ms":50}

class DuoTests(unittest.TestCase):
    def setUp(self):
        self.c=Contract("test",0,900,100.,True)
    def test_forecast_spot_orderbooks_only_and_warmup(self):
        e=Estimator()
        for t in range(100,145):
            p=100+t*.01
            spots={"A":book(t,p-.01,p+.01),"B":book(t,p-.02,p+.02)}
            a=e.forecast(self.c,spots,t)
        self.assertIsNotNone(a["up"])
        self.assertAlmostEqual(a["up"]+a["down"],1)
        spots["Polymarket US"]=book(t,.1,.2)
        b=e.forecast(self.c,spots,t)
        self.assertEqual(a["up"],b["up"])
        spots["Polymarket US"]=book(t,.8,.9)
        self.assertEqual(b["up"],e.forecast(self.c,spots,t)["up"])
        self.assertIsNone(e.forecast(self.c,spots,t+5)["up"])
    def test_forecast_stabilizes_a_spot_shock_and_resets_on_rollover(self):
        e=Estimator();c=Contract("first",0,900,50000.,True)
        for t in range(100,170):
            a=e.forecast(c,{"A":book(t,49999,50001),"B":book(t,49999,50001)},t)
        shock=e.forecast(c,{"A":book(170,50079,50081),"B":book(170,50079,50081)},170)
        self.assertGreater(shock["raw_up"],shock["up"])
        self.assertLessEqual(abs(shock["up"]-a["up"]),.025+1e-9)
        self.assertAlmostEqual(shock["up"]+shock["down"],1.)
        repeat=e.forecast(c,{"A":book(170,50079,50081),"B":book(170,50079,50081)},170)
        self.assertEqual(shock["up"],repeat["up"])
        new=Contract("second",0,900,50000.,True)
        out=e.forecast(new,{"A":book(171,50079,50081),"B":book(171,50079,50081)},171)
        self.assertAlmostEqual(out["up"],.5+.7*(out["raw_up"]-.5))
    def test_last_minute_missing_proxy_samples(self):
        e=Estimator()
        for t in range(850,890):
            spots={"A":book(t,101,101.02),"B":book(t,101,101.02)}
            a=e.forecast(self.c,spots,t)
        self.assertIsNone(a["up"])
        self.assertIn("Missing samples",a["status"])
    def test_paper_budget_only_later_quote_and_settlement(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100,latency=LAT)
        self.assertTrue(all(not v["positions"] for v in state(s)["models"].values()))
        tick(s,self.c,book(100,.47,.48),f,100.1,latency=LAT)
        self.assertTrue(all(not v["positions"] for v in state(s)["models"].values()))
        tick(s,self.c,book(101,.47,.48),f,101,latency=LAT)
        for v in state(s)["models"].values():
            self.assertEqual(len(v["positions"]),1)
            p=v["positions"][0]
            self.assertGreaterEqual(p["cost"]-p["fee"],10)
            self.assertLessEqual(p["cost"],12.50)
            self.assertAlmostEqual(v["cash"]+p["cost"],50)
        resolve(s,self.c,1,901)
        for v in state(s)["models"].values():
            self.assertEqual(v["positions"],[])
            self.assertAlmostEqual(v["cash"],50+v["realized"])
    def test_rest_and_stale_books_no_entry(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48,"rest"),f,100,latency=LAT)
        tick(s,self.c,book(101,.47,.48,"rest"),f,101,latency=LAT)
        tick(s,self.c,book(100,.47,.48),f,104,latency=LAT)
        self.assertTrue(all(not v["positions"] and v["pending"] is None for v in state(s)["models"].values()))
    def test_model_percentages_scored_only_on_official_outcome(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(600,.47,.48),f,600,latency=LAT)
        self.assertFalse(state(s)["scores"])
        resolve(s,self.c,0,901)
        self.assertEqual(state(s)["scores"]["300"]["n"],1)
        self.assertAlmostEqual(state(s)["scores"]["300"]["brier_sum"],.64)
    def test_unknown_latency_means_no_paper_orders(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100)
        self.assertTrue(all(not v["pending"] for v in state(s)["models"].values()))
    def test_partial_fill_does_not_invent_remaining_depth(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100,latency=LAT)
        tick(s,self.c,book(100.1,.47,.48,depth=5),f,100.1,latency=LAT)
        for v in state(s)["models"].values():
            self.assertEqual(v["positions"][0]["qty"],5)
            self.assertEqual(v["partial"],1)
            self.assertLess(v["positions"][0]["cost"],10)
    def test_quote_cannot_precede_measured_arrival(self):
        intent=dict(arrival=100.05,event=100)
        self.assertIsNone(arrival_quote(intent,book(100.02,.4,.5),(),100.03))
        self.assertIsNone(arrival_quote(intent,book(103,.4,.5),(),103))
        self.assertEqual(arrival_quote(intent,book(100.1,.4,.5),(),100.1).exchange_ts,100.1)
    def test_quant_can_buy_unfavored_side_with_edge(self):
        s={};f=dict(up=.40,down=.60,momentum=0.,imbalance=0.,volatility=.1)
        tick(s,self.c,book(100,.20,.21),f,100,latency=LAT)
        self.assertEqual(state(s)["models"]["Quant"]["pending"]["side"],"UP")
    def test_scapper_exit_is_delayed_and_can_partial(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100,latency=LAT)
        tick(s,self.c,book(100.1,.47,.48),f,100.1,latency=LAT)
        v=state(s)["models"]["Profit Scalper"];p=v["positions"][0];qty=p["qty"]
        tick(s,self.c,book(103,.60,.61),f,103,latency=LAT)
        self.assertEqual(p["qty"],qty);self.assertIn("exit_order",p)
        tick(s,self.c,book(103.1,.60,.61,depth=5),f,103.1,latency=LAT)
        self.assertEqual(p["qty"],qty-5)
        self.assertEqual(v["wins"],0)
        resolve(s,self.c,1,901)
        self.assertEqual(v["positions"],[])
        self.assertAlmostEqual(v["cash"],50+v["realized"])
    def test_fast_overlay_detects_first_counter_tick_before_estimator_warmup(self):
        import threading
        clock=[100.];price=[100.]
        class Spots:
            def snapshot(self):
                t=clock[0];p=price[0]
                return {"A":book(t,p-.01,p+.01),"B":book(t,p-.01,p+.01)},{}
        class Market:
            lock=threading.Lock()
            contract=self.c
            def snapshot(self,c):return book(clock[0],.50,.51),None
        fast=FastOverlay(Spots(),Market(),clock=lambda:clock[0])
        for t,p in ((100.,100.),(100.1,101.),(100.2,102.),(100.3,101.2)):
            clock[0]=t;price[0]=p;overlay=fast.step()
        self.assertIsNone(overlay["up"])
        self.assertAlmostEqual(overlay["manual_context"]["fast_move"],-.8)
        self.assertEqual(overlay["manual_context"]["rise_before_high"],2)
        from horizon.manual_scalper import candidate
        sig,_=candidate(self.c,book(clock[0],.50,.51),overlay,clock[0])
        self.assertEqual(sig[:2],("DOWN","reversal"))
    def test_fast_overlay_rollover_and_aged_market(self):
        import threading
        class Spots:
            def snapshot(self):
                return {"A":book(clock[0],100,100.01),"B":book(clock[0],100,100.01)},{}
        class Market:
            lock=threading.Lock()
            contract=self.c
            def snapshot(self,c):return book(clock[0]-age[0],.48,.49),None
        clock=[100];age=[0];market=Market()
        fast=FastOverlay(Spots(),market,clock=lambda:clock[0])
        for i in range(45):clock[0]=100+i;ov=fast.step()
        self.assertIsNotNone(ov["up"])
        self.assertAlmostEqual(ov["contract_up_mid"],.485)
        self.assertAlmostEqual(fast.series[-1][3],.485)
        age[0]=4;clock[0]+=1;ov=fast.step()
        self.assertNotIn("contract_up_mid",ov);self.assertIsNone(fast.series[-1][3])
        self.assertIsNotNone(ov["up"]);self.assertIn("aged",ov["status"])
        age[0]=9;clock[0]+=1;ov=fast.step()
        self.assertIsNone(ov["up"])
        clock[0]=900;ov=fast.step()
        self.assertIsNone(ov["up"]);self.assertEqual(fast.series,[])
    def opening_overlay(self,up,now,slug="test"):
        return dict(up=up,down=1-up,slug=slug,market_event=now,spot_event=now)
    def test_opening_guess_locked_once_and_scored_not_traded(self):
        s={};records={};opening_capture(records,self.c,self.opening_overlay(.62,4),4)
        opening_capture(records,self.c,self.opening_overlay(.20,9),9)
        self.assertEqual(records["0"]["side"],"UP")
        self.assertEqual(records["0"]["initial_probability"],.62)
        self.assertTrue(ingest_openings(s,records.values()))
        self.assertFalse(ingest_openings(s,records.values()))
        self.assertEqual(opening_state(state(s))["wins"],0)
        self.assertTrue(all(v["cash"]==50 for v in state(s)["models"].values()))
        resolve(s,self.c,1,901)
        o=opening_state(state(s));self.assertEqual((o["wins"],o["losses"]),(1,0))
        self.assertEqual(o["recent"][-1]["status"],"won")
        resolve(s,self.c,1,902)
        self.assertEqual(o["wins"],1)
    def test_rollover_price_check_is_fast_and_does_not_change_official_score(self):
        from horizon.duo import check_opening_rollover
        s={};records={}
        opening_capture(records,self.c,self.opening_overlay(.62,4),4)
        ingest_openings(s,records.values());d=state(s);o=opening_state(d)
        next_c=Contract("next",900,1800,100.,True)
        self.assertFalse(check_opening_rollover(d,next_c,899))
        self.assertTrue(check_opening_rollover(d,next_c,901))
        self.assertEqual(o["pending"]["test"]["price_check"]["outcome"],"UP")
        self.assertTrue(o["pending"]["test"]["price_check"]["correct"])
        self.assertFalse(check_opening_rollover(d,next_c,902))
        self.assertEqual(o["wins"],0)
        resolve(s,self.c,0,930)
        self.assertEqual((o["wins"],o["losses"]),(0,1))
        self.assertEqual(o["recent"][0]["outcome"],"DOWN")

    def test_history_order_uses_window_not_arrival(self):
        s={};records={}
        newer=Contract("next",900,1800,100.,True)
        opening_capture(records,self.c,self.opening_overlay(.62,4),4)
        opening_capture(records,newer,self.opening_overlay(.38,904,"next"),904)
        ingest_openings(s,records.values())
        resolve(s,newer,0,1801)
        resolve(s,self.c,1,1802)
        self.assertEqual([x["start"] for x in opening_state(state(s))["recent"]],[0,900])

    def test_recent_opening_retries_and_prioritization(self):
        from horizon.duo import settlement_retry_delay, settlement_priority
        from horizon.feeds import SettlementUnavailable
        err=SettlementUnavailable("not ready",404)
        older=Contract("old",-900,0,100.,True)
        self.assertEqual(settlement_retry_delay(self.c,901,True,err),2)
        self.assertEqual(settlement_retry_delay(self.c,901,True,SettlementUnavailable("rate limit",429)),15)
        self.assertEqual(settlement_retry_delay(self.c,970,True,err),15)
        self.assertLess(settlement_priority(self.c,901,True),settlement_priority(older,901,True))

    def test_opening_missed_not_backfilled_and_no_midwindow_start(self):
        records={};opening_capture(records,None,{},2)
        opening_capture(records,self.c,self.opening_overlay(.90,61),61)
        self.assertEqual(records["0"]["status"],"missed")
        s={};ingest_openings(s,records.values());self.assertEqual(opening_state(state(s))["missed"],1)
        records={};opening_capture(records,self.c,self.opening_overlay(.90,100),100)
        self.assertEqual(records,{})
    def test_opening_uses_fresh_current_window_and_down_loss(self):
        records={};ov=self.opening_overlay(.40,2);ov["spot_event"]=-1
        opening_capture(records,self.c,ov,2)
        self.assertEqual(records["0"]["status"],"waiting")
        ov=self.opening_overlay(.40,51);ov.pop("market_event");ov["contract_up_mid"]=.90
        opening_capture(records,self.c,ov,51)
        self.assertEqual(records["0"]["side"],"DOWN")
        s={};ingest_openings(s,records.values());resolve(s,self.c,1,901)
        self.assertEqual(opening_state(state(s))["losses"],1)
    def test_opening_waits_on_weak_or_disagreeing_signal_then_locks_underdog(self):
        records={};ov=self.opening_overlay(.51,4);ov["raw_up"]=.51
        opening_capture(records,self.c,ov,4)
        self.assertEqual(records["0"]["status"],"waiting")
        ov=self.opening_overlay(.46,22);ov["raw_up"]=.55
        opening_capture(records,self.c,ov,22)
        self.assertEqual(records["0"]["status"],"waiting")
        ov=self.opening_overlay(.49,58);ov["raw_up"]=.49;ov["contract_up_mid"]=.9
        opening_capture(records,self.c,ov,58)
        self.assertEqual(records["0"]["side"],"DOWN")
        opening_capture(records,self.c,self.opening_overlay(.9,59),59)
        self.assertEqual(records["0"]["side"],"DOWN")
    def test_opening_wait_reason_and_tentative_direction(self):
        records={}
        opening_capture(records,None,{},1)
        self.assertIn("verified current-window",records["0"]["reason"])
        opening_capture(records,self.c,self.opening_overlay(.51,4),4)
        self.assertEqual(records["0"]["candidate_side"],"UP")
        self.assertEqual(records["0"]["status"],"waiting")
        self.assertIn("stronger",records["0"]["reason"])
        opening_capture(records,None,{},61)
        self.assertEqual(records["0"]["status"],"missed")
        self.assertNotIn("candidate_side",records["0"])

    def test_opening_recovery_works_without_relaxing_execution(self):
        import threading
        clock=[850.];contract=Contract("new",900,1800,100.,True)
        class Spots:
            def snapshot(self):return {},{}
        class Recovery:
            def snapshot(self,c):
                t=clock[0]
                return {"A":Book([(104.99,1000)],[(105.01,1000)],t,.01,None,"rest",.1)},{}
        class Market:
            lock=threading.Lock()
            contract=None
            def snapshot(self,c):return None,"market unavailable"
        market=Market()
        fast=FastOverlay(Spots(),market,clock=lambda:clock[0],spot_recovery=Recovery())
        for t in range(850,931):
            clock[0]=float(t)
            if t>=900:market.contract=contract
            ov=fast.step()
            if t==929:
                self.assertEqual(fast.opening_records()[0]["status"],"waiting")
                self.assertIn("30s",fast.opening_records()[0]["reason"])
        self.assertIsNone(ov["up"])
        self.assertIsNotNone(ov["opening_up"])
        r=fast.opening_records()[0]
        self.assertEqual((r["status"],r["side"],r["seconds"]),("locked","UP",30))
        self.assertIn("HTTP-age verified REST",r["source"])
        self.assertEqual(ov["opening_venues"],1)

    def test_receipt_only_or_stale_rest_is_not_opening_evidence(self):
        from horizon.duo import opening_observed_at
        b=Book([(99,1)],[(101,1)],10,.01,None,"rest",None)
        self.assertIsNone(opening_observed_at(b,10))
        b.cache_age=1.5
        self.assertEqual(opening_observed_at(b,10),8.5)
        self.assertIsNone(opening_observed_at(b,11))
        b.exchange_ts=1.
        self.assertIsNone(opening_observed_at(b,10))

    def test_opening_restores_committed_direction_after_restart(self):
        from unittest.mock import patch
        from horizon import duo
        s={};records={}
        opening_capture(records,self.c,self.opening_overlay(.65,10),10)
        ingest_openings(s,records.values())
        fast=FastOverlay(None,None)
        with patch.object(duo,"_latest",{"opening":opening_state(state(s))}),patch.object(fast.thread,"start"):
            fast.start()
        fast.capture_opening(self.c,self.opening_overlay(.1,30),30)
        self.assertEqual(fast.opening_records()[0]["side"],"UP")
    def test_large_movement_risk_bounded_and_monotonic(self):
        a=risk_meter(50000,.1,60);b=risk_meter(50000,2,60);c=risk_meter(50000,10,60)
        self.assertEqual(a["threshold"],25)
        self.assertTrue(0<=a["score"]<b["score"]<c["score"]<=10)
        self.assertLess(risk_meter(50000,2,5)["score"],b["score"])
        self.assertEqual(risk_meter(50000,2,0)["score"],0)
if __name__=="__main__":unittest.main()
