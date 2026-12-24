import tempfile,unittest,time,threading
from horizon.live_worker import Runner
from horizon.live_control import Control,ControlError
from horizon.live_execution import terminal
from test_live_intents import fixture
from horizon import luxury as core, luxury_match
from horizon.live_intents import paper_entries

SECRET="unit-test-only-owner"
def copies_for(paper,name,sample):
    markets,books,now=sample
    state={"engines":{name:paper},"strategy_revision":core.REVISION}
    prior=luxury_match.before(state)
    core._strategy_tick(state,markets,books,now,[])
    return paper_entries(state,prior,books,now)

class FakeVenue:
    def __init__(self,mode="full"):
        self.mode=mode;self.orders=[];self.positions={};self.cash=1000.
    def snapshot(self):return self.cash,dict(self.positions),[]
    def submit(self,i):
        self.orders.append(i)
        if self.mode=="timeout":raise TimeoutError()
        return {"id":"fake-id"}
    def order(self,oid):
        i=self.orders[-1];q=i.qty if self.mode=="full" else i.qty//2 if self.mode=="partial" else 0
        p=i.limit
        signed=q*(1 if i.yes_side else -1)
        if i.action=="SELL":
            remaining=self.positions.get(i.market_slug,0)-signed
            self.positions={i.market_slug:remaining} if remaining else {}
        else:self.positions={i.market_slug:signed} if q else {}
        return {"id":oid,"marketSlug":i.market_slug,"state":"ORDER_STATE_FILLED" if q==i.qty else "ORDER_STATE_CANCELED","cumQuantity":q,"avgPx":{"value":p if i.yes_side else 1-p},"commissionNotionalTotalCollected":{"value":.01 if q else 0}}

class RunnerTests(unittest.TestCase):
    def exercise(self,name,side,mode="full"):
        with tempfile.TemporaryDirectory() as d:
            clock=[0.]
            ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            venue=FakeVenue(mode);r=Runner(ctrl,venue,clock=lambda:clock[0]);r.initialize()
            samples=list(fixture(name,side));clock[0]=samples[0][2]
            r.step(*samples[0]);self.assertTrue(ctrl.read()["execution_available"]);self.assertFalse(ctrl.read()["enabled"])
            self.assertFalse(venue.orders)
            ctrl.select(name,SECRET,True)
            paper=core.new_account()
            for sample in samples:
                clock[0]=sample[2];r.transaction(lambda s,_:s.update(heartbeat=clock[0]))
                copies=copies_for(paper,name,sample)
                if copies:original=copies[0]
                r.offer(*sample,copies);r.step(*sample)
            self.assertEqual(len(venue.orders),1)
            i=venue.orders[0];self.assertEqual(i.side,side);self.assertEqual(i.strategy,name);self.assertGreater(i.qty,0)
            self.assertLessEqual(i.limit,original.limit+1e-8)
            state=r.transaction(lambda s,_:s)
            if mode=="timeout":
                self.assertTrue(state["unresolved"]);self.assertFalse(ctrl.read()["enabled"])
                second=Runner(ctrl,venue,clock=lambda:clock[0]);second.initialize();second.step(*samples[-1])
                self.assertEqual(len(venue.orders),1);self.assertTrue(ctrl.read()["unresolved"])
                with self.assertRaises(ControlError):ctrl.select(name,SECRET,True)
                return
            self.assertIsNone(state["unresolved"])
            expected=i.qty if mode=="full" else i.qty//2 if mode=="partial" else 0
            self.assertEqual(sum(p["qty"] for p in state["accounts"][name]["positions"]),expected)
            ctrl.select("Consensus Scaled" if name!="Consensus Scaled" else "Dislocation",SECRET,False)
            self.assertFalse(ctrl.read()["enabled"])
            self.assertEqual(len(venue.orders),1)
    def test_each_model_both_directions(self):
        from horizon.live_intents import SETTLEMENT_MODELS
        for name in SETTLEMENT_MODELS:
            for side in ("UP","DOWN"):
                with self.subTest(name=name,side=side):self.exercise(name,side)
    def test_partial_zero_and_ambiguous(self):
        for mode in ("partial","zero","timeout"):
            with self.subTest(mode=mode):self.exercise("Consensus Scaled","UP",mode)
    def test_interlock(self):
        with tempfile.TemporaryDirectory() as d:
            c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET})
            r=Runner(c,FakeVenue());r.initialize();r.step([],{},0)
            with self.assertRaises(ControlError):c.select("Dislocation",SECRET,True)
            self.assertFalse(c.read()["execution_available"])


class WorkerRecoveryTests(unittest.TestCase):
    def test_startup_retry_and_off_ticks_reuse_connection(self):
        with tempfile.TemporaryDirectory() as d:
            env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"}
            class FlakyControl(Control):
                calls=0
                def connect(self):
                    self.calls+=1
                    if self.calls==1:raise OSError("temporary startup fault")
                    return super().connect()
            c=FlakyControl(d+"/db",env=env);r=Runner(c,FakeVenue())
            try:
                r.start()
                observer=Control(d+"/db",env=env)
                until=time.monotonic()+5
                while time.monotonic()<until and not observer.read()["execution_available"]:time.sleep(.05)
                self.assertTrue(observer.read()["execution_available"])
                self.assertFalse(observer.read()["enabled"])
                for _ in range(80):r.offer([],{},time.time());time.sleep(.005)
                self.assertEqual(c.calls,2)
                self.assertFalse(r.venue.orders)
            finally:r.shutdown()
    def test_stale_armed_worker_disarms_before_evaluating_entries(self):
        with tempfile.TemporaryDirectory() as d:
            clock=[100.]
            c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            r=Runner(c,FakeVenue(),clock=lambda:clock[0]);r.initialize();r.step([],{},100)
            c.select("Dislocation",SECRET,True)
            clock[0]=116.;r.step([],{},116)
            self.assertFalse(c.read()["enabled"]);self.assertFalse(r.venue.orders)


class ModelRiskCopyTests(unittest.TestCase):
    def test_live_risk_amount_across_balances_or_skip(self):
        # Not a venue test: every submission uses FakeVenue.
        name="Dislocation"
        for cash,expected in ((10,False),(25,False),(100,True),(10000,True)):
            with self.subTest(cash=cash),tempfile.TemporaryDirectory() as d:
                first,second=list(fixture(name,"UP"));clock=[first[2]]
                c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
                v=FakeVenue();v.cash=cash;r=Runner(c,v,clock=lambda:clock[0]);r.initialize()
                r.step([],{},clock[0]);c.select(name,SECRET,True)
                paper=core.new_account()
                for frame in (first,second):
                    clock[0]=frame[2];r.transaction(lambda s,_:s.update(heartbeat=clock[0]))
                    r.offer(*frame,copies_for(paper,name,frame));r.step(*frame)
                self.assertEqual(bool(v.orders),expected)
                if expected:
                    i=v.orders[0]
                    from horizon.live_intents import maximum_debit,live_budget
                    account=core.new_account();account.update(cash=cash,equity=cash,peak=cash)
                    self.assertLessEqual(maximum_debit(i.qty,i.limit,clock[0]),live_budget(name,account,i.limit,clock[0],i.model_position)+1e-8)
                    if cash==100:self.assertNotEqual(i.qty,paper["positions"][0]["qty"])
                else:self.assertIn("budget",c.read()["reason"])

    def test_no_replay_of_entry_while_off(self):
        name="Ultra Opportunity";frame=next(fixture(name,"UP"));clock=[frame[2]]
        with tempfile.TemporaryDirectory() as d:
            c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            v=FakeVenue();r=Runner(c,v,clock=lambda:clock[0]);r.initialize();r.step([],{},clock[0])
            paper=core.new_account();r.offer(*frame,copies_for(paper,name,frame))
            clock[0]+=.1;c.select(name,SECRET,True)
            r.step(*frame)
            self.assertFalse(v.orders)

class EarlyExitCopyTests(unittest.TestCase):
    def test_all_early_exit_models_both_sides(self):
        from horizon.live_intents import EARLY_EXIT_MODELS,paper_exits
        from horizon.feeds import Contract,Book
        for name in EARLY_EXIT_MODELS:
            for side in ("UP","DOWN"):
                for mode in ("full","partial","zero"):
                    with self.subTest(name=name,side=side,mode=mode),tempfile.TemporaryDirectory() as d:
                        clock=[300.]; c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
                        venue=FakeVenue();runner=Runner(c,venue,clock=lambda:clock[0]);runner.initialize()
                        runner.step([],{},clock[0]);c.select(name,SECRET,True)
                        contract=Contract("experimental",0,900,100.,True)
                        paper=core.new_account();state={"engines":{name:paper}}
                        b=Book([(.49,1000)],[(.50,1000)],clock[0],0,clock[0])
                        if side=="DOWN":b=b.opposite()
                        books={contract.slug:b};prior=luxury_match.before(state)
                        fee=core.sweep_details([(.50,1000)],40,core.theta_at(clock[0]))[2]
                        p=core.position(contract,side,40,20.,fee,clock[0],None,core.REVISION)
                        p["execution_limit"]=.5;p["research_probability_proxy"]=.9;p["research_edge_floor"]=.015;paper["positions"].append(p)
                        copies=paper_entries(state,prior,books,clock[0]);self.assertEqual(len(copies),1)
                        runner.offer([(contract,b,{})],books,clock[0],copies);runner.step([(contract,b,{})],books,clock[0])
                        self.assertEqual(len(venue.orders),1)
                        held=runner.transaction(lambda s,_:s["accounts"][name]["positions"][0]["qty"])
                        self.assertGreater(held,0)
                        with self.assertRaises(ControlError):c.select("Consensus Scaled",SECRET,True)
                        clock[0]=330.;runner.transaction(lambda s,_:s.update(heartbeat=clock[0]))
                        b=Book([(.60,1000)],[(.61,1000)],clock[0],0,clock[0])
                        if side=="DOWN":b=b.opposite()
                        books={contract.slug:b};sb=b if side=="UP" else b.opposite()
                        qty,g,fee,_=core.sweep_details(sb.bids,40,core.theta_at(clock[0]),side="SELL")
                        closed=[];core.close(paper,p,qty,g-fee,fee,clock[0],"Executable sale > proxy hold value",closed,name)
                        exits=paper_exits(closed,books,clock[0]);self.assertEqual(len(exits),1);self.assertEqual(exits[0].action,"SELL")
                        venue.mode=mode
                        runner.offer([(contract,b,{})],books,clock[0],exits);runner.step([(contract,b,{})],books,clock[0])
                        self.assertEqual(len(venue.orders),2);self.assertEqual(venue.orders[-1].action,"SELL");self.assertEqual(venue.orders[-1].qty,held)
                        a=runner.transaction(lambda s,_:s["accounts"][name])
                        remaining=0 if mode=="full" else held-held//2 if mode=="partial" else held
                        self.assertEqual(sum(p["qty"] for p in a["positions"]),remaining)
                        runner.offer([(contract,b,{})],books,clock[0],exits);runner.step([(contract,b,{})],books,clock[0])
                        self.assertEqual(len(venue.orders),2)
    def test_sell_wire_intents(self):
        from horizon.live_execution import Venue
        from types import SimpleNamespace
        class Wire(Venue):
            def request(self,method,path,body=None):return body
        for yes in (True,False):
            i=SimpleNamespace(action="SELL",limit=.601,market_slug="fake",qty=5,yes_side=yes)
            result=Wire({}).submit(i)
            self.assertEqual(result["intent"],"ORDER_INTENT_SELL_LONG" if yes else "ORDER_INTENT_SELL_SHORT")
            self.assertEqual(float(result["price"]["value"]),.61 if yes else .39)
            r={"id":"x","marketSlug":"fake","state":"ORDER_STATE_FILLED","cumQuantity":5,"avgPx":{"value":.62 if yes else .38},"commissionNotionalTotalCollected":{"value":.01}}
            self.assertAlmostEqual(terminal(r,i,"x")["gross"],3.1)

class AccountOutageTests(unittest.TestCase):
    def test_transient_account_failure_pauses_without_disarming_and_never_replays(self):
        from urllib.error import HTTPError
        name="Ultra Balanced"
        with tempfile.TemporaryDirectory() as d:
            clock=[100.]
            ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            class VenueWithOutage(FakeVenue):
                code=None
                def snapshot(self):
                    if self.code:raise HTTPError("https://example.invalid",self.code,"test",{},None)
                    return super().snapshot()
            venue=VenueWithOutage();r=Runner(ctrl,venue,clock=lambda:clock[0]);r.initialize()
            r.step([],{},clock[0]);self.assertTrue(ctrl.select(name,SECRET,True)["enabled"])
            for code in (429,503):
                clock[0]+=1.;venue.code=code;r.step([],{},clock[0])
                status=ctrl.read()
                self.assertTrue(status["enabled"]);self.assertFalse(status["execution_available"]);self.assertIn(str(code),status["reason"])
                self.assertFalse(venue.orders)
                clock[0]+=2.;venue.code=None;r.step([],{},clock[0])
                self.assertTrue(ctrl.read()["enabled"]);self.assertTrue(ctrl.read()["execution_available"])
                self.assertFalse(venue.orders)
            clock[0]+=1;venue.code=401;r.step([],{},clock[0])
            status=ctrl.read();self.assertFalse(status["enabled"]);self.assertIn("401",status["last_disarm"]["reason"])
            clock[0]+=2;venue.code=None;r.step([],{},clock[0])
            self.assertFalse(ctrl.read()["enabled"]);self.assertTrue(ctrl.read()["execution_available"])
            self.assertFalse(venue.orders)
    def test_owner_can_turn_off_during_outage(self):
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as d:
            clock=[100.]
            ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            venue=FakeVenue();r=Runner(ctrl,venue,clock=lambda:clock[0]);r.initialize()
            r.step([],{},clock[0]);ctrl.select("Ultra Balanced",SECRET,True)
            def fail():raise HTTPError("https://example.invalid",429,"test",{},None)
            venue.snapshot=fail;clock[0]+=1;r.step([],{},clock[0]);self.assertTrue(ctrl.read()["enabled"])
            ctrl.select("Ultra Balanced",SECRET,False)
            venue.snapshot=lambda:(1000.,{},[]);clock[0]+=2;r.step([],{},clock[0])
            self.assertFalse(ctrl.read()["enabled"]);self.assertFalse(venue.orders)

class OrderConfirmationTests(unittest.TestCase):
    def test_ack_terminal_and_delayed_order_lookup(self):
        from urllib.error import HTTPError
        name="Dislocation"
        for synchronous in (True,False):
            with self.subTest(synchronous=synchronous),tempfile.TemporaryDirectory() as d:
                frames=list(fixture(name,"UP"));clock=[frames[0][2]]
                ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
                class VenueWithConfirmation(FakeVenue):
                    reads=0
                    def submit(self,i):
                        ack=super().submit(i)
                        if synchronous:
                            terminal_order=super().order(ack["id"])
                            ack["executions"]=[{"order":{**terminal_order,"state":"ORDER_STATE_NEW"}},{"order":terminal_order}]
                        return ack
                    def order(self,oid):
                        self.reads+=1
                        if self.reads==1:raise HTTPError("https://example.invalid",404,"not indexed",{},None)
                        return super().order(oid)
                venue=VenueWithConfirmation();r=Runner(ctrl,venue,clock=lambda:clock[0]);r.initialize()
                r.step([],{},clock[0]);ctrl.select(name,SECRET,True);paper=core.new_account()
                for frame in frames:
                    clock[0]=frame[2];r.transaction(lambda s,_:s.update(heartbeat=clock[0]))
                    r.offer(*frame,copies_for(paper,name,frame));r.step(*frame)
                self.assertEqual(len(venue.orders),1)
                if synchronous:
                    self.assertEqual(venue.reads,0);self.assertFalse(ctrl.read()["unresolved"])
                else:
                    self.assertTrue(ctrl.read()["unresolved"]);self.assertTrue(ctrl.read()["enabled"])
                    self.assertFalse(ctrl.read()["execution_available"])
                    clock[0]+=2;r.step([],{},clock[0])
                    self.assertEqual(venue.reads,2);self.assertFalse(ctrl.read()["unresolved"])
                    self.assertEqual(len(venue.orders),1)
                self.assertEqual(ctrl.read()["last_copy"]["status"],"Venue confirmed full fill")
                clock[0]+=1;r.step([],{},clock[0]);self.assertEqual(ctrl.read()["live_position_state"],"open")
    def test_fresh_paper_event_after_transient_read_failure(self):
        from urllib.error import HTTPError
        name="Dislocation";frames=list(fixture(name,"UP"));clock=[frames[0][2]]
        with tempfile.TemporaryDirectory() as d:
            ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            class TemporaryVenue(FakeVenue):
                fail=False
                def snapshot(self):
                    if self.fail:raise HTTPError("https://example.invalid",429,"test",{},None)
                    return super().snapshot()
            v=TemporaryVenue();r=Runner(ctrl,v,clock=lambda:clock[0]);r.initialize();r.step([],{},clock[0]);ctrl.select(name,SECRET,True)
            paper=core.new_account()
            first,second=frames
            r.offer(*first,copies_for(paper,name,first));r.step(*first)
            clock[0]=second[2];r.transaction(lambda s,_:s.update(heartbeat=clock[0]))
            r.offer(*second,copies_for(paper,name,second));v.fail=True;r.step(*second)
            self.assertEqual(len(v.orders),0)
            clock[0]+=2;v.fail=False;r.step(*second)
            self.assertEqual(len(v.orders),1);self.assertTrue(ctrl.read()["enabled"])
