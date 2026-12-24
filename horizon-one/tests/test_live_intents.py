import copy,json,unittest
from horizon import luxury as core,live_intents as live
from horizon.feeds import Book,Contract

def fixture(name,side):
    if name=="Dislocation":start,end,minute,mid,prior=0,3600,15,.75,.80
    elif name=="Echo Revised":start,end,minute,mid,prior=0,3600,40,.94,.90
    elif name=="Ultra Opportunity":start,end,minute,mid,prior=0,900,5,.65,.65
    elif name=="Consensus Ultra":start,end,minute,mid,prior=0,900,4,.84,.80
    else:start,end,minute,mid,prior=2700,3600,9,.83,.79
    c=Contract(name,start,end,100.,True)
    if side=="DOWN":mid,prior=1-mid,1-prior
    for i in range(2):
        t=start+60*(minute+i);b=Book([(round(mid-.01,6),1000)],[(round(mid+.01,6),1000)],t,0,t)
        f=dict(minute=minute+i,minute_event=t,prior_mid=prior,predictions={})
        if name=="Ultra Opportunity":
            f["ultra_opportunity"]=dict(event=t,fresh_venues=2,spot_venues=2,receipt_venues=0,
                minute=minute+i,spot_z=1.5,caution=False,sides={side:dict(proxy_edge=.11,
                proxy_probability=.92,ask=(b if side=="UP" else b.opposite()).asks[0][0],supplemental_hypothesis=True)})
        yield [(c,b,f)],{c.slug:b},t

class LiveParity(unittest.TestCase):
    def test_all_seven_both_sides_shared_decisions(self):
        for name in live.SETTLEMENT_MODELS:
            for side in ("UP","DOWN"):
                with self.subTest(model=name,side=side):
                    paper=core.new_account();account=core.new_account()
                    got=False
                    for markets,books,now in fixture(name,side):
                        orig=copy.deepcopy(account)
                        proposal=live.plan(name,account,markets,books,now)
                        self.assertEqual(account,orig)
                        core._strategy_tick({"strategy_revision":core.REVISION,"engines":{name:paper}},markets,books,now,[])
                        self.assertEqual(proposal.next_account,paper)
                        if proposal.intent:
                            i=proposal.intent;got=True;self.assertEqual(i.side,side)
                            p=paper["positions"][0]
                            self.assertEqual(i.qty,p["qty"]);self.assertAlmostEqual(i.modeled_gross+i.modeled_fee,p["cost"])
                            self.assertEqual(i.yes_side,side=="UP")
                            from horizon import luxury_match
                            audit=luxury_match.state({})
                            luxury_match.record(audit,p,"BUY",i.qty,i.modeled_gross,i.modeled_fee,i.limit,books,now,strategy=name)
                            self.assertEqual(i.decision_key,audit["pending"][0]["decision_key"])
                            account=live.reconcile(proposal,qty=i.qty,gross=i.modeled_gross,fee=i.modeled_fee,books=books,now=now)
                            # The only metadata difference for identical execution is its source label.
                            account["positions"][0]["execution_model"]=p["execution_model"]
                            self.assertAlmostEqual(account["cash"],paper["cash"])
                            self.assertAlmostEqual(account["fees"],paper["fees"])
                            self.assertAlmostEqual(account["equity"],paper["equity"])
                        else:account=proposal.next_account
                    self.assertTrue(got)
    def test_partial_and_zero_fill_not_paper_position(self):
        name="Consensus Scaled";v=core.new_account()
        for markets,books,now in fixture(name,"UP"):
            d=live.plan(name,v,markets,books,now)
            if not d.intent:v=d.next_account
        i=d.intent;qty=i.qty//2;gross=qty*.83;fee=.5
        a=live.reconcile(d,qty=qty,gross=gross,fee=fee,books=books,now=now)
        self.assertEqual(a["positions"][0]["qty"],qty);self.assertAlmostEqual(a["cash"],1000-gross-fee)
        z=live.reconcile(d,qty=0,gross=0,fee=0,books=books,now=now)
        self.assertFalse(z["positions"]);self.assertAlmostEqual(z["cash"],1000)
        self.assertIn("confirmed no fill",z["reason"])
        for args in ((None,0,0),(i.qty+1,1,0),(1,i.limit+.01,0)):
            with self.assertRaises(ValueError):live.reconcile(d,qty=args[0],gross=args[1],fee=args[2],books=books,now=now)
    def test_switch_keeps_old_holdings(self):
        v=core.new_account();v["pending"]={"some":"unfilled signal"};v["positions"]=[{"id":"old"}]
        state={"selected":"Consensus","accounts":{"Consensus":v},"unresolved_order":None}
        result=live.switch_preference(state,"Consensus Scaled")
        self.assertEqual(result["selected"],"Consensus Scaled")
        self.assertEqual(result["accounts"]["Consensus"]["positions"],v["positions"])
        self.assertIsNone(result["accounts"]["Consensus"]["pending"]);self.assertTrue(v["pending"])
        with self.assertRaises(ValueError):live.switch_preference(dict(state,unresolved_order="unknown"),"Consensus Scaled")
        with self.assertRaises(ValueError):live.switch_preference(state,"Echo Original")


class ModelRiskSizing(unittest.TestCase):
    def test_balance_sizing_and_price_limit(self):
        from horizon.live_intents import Intent,copy_decision,maximum_debit,live_budget
        c=Contract("copy",0,900,100.,True);now=300
        b=Book([(.49,1000)],[(.50,1000)],now,0,now)
        p=core.position(c,"UP",2,1.,.01,now,None,core.REVISION)
        i=Intent("Ultra Opportunity",core.REVISION,p["id"],c.slug,"UP",True,2,.55,now,1.,.01,p)
        quantities=[]
        for cash in (25.,100.,10000.):
            account=core.new_account();account.update(cash=cash,equity=cash,peak=cash)
            d,err=copy_decision(account,i,cash,{c.slug:b},now)
            self.assertIsNone(err);quantities.append(d.intent.qty)
            self.assertLessEqual(maximum_debit(d.intent.qty,d.intent.limit,now),live_budget(i.strategy,account,i.limit,now,p)+1e-8)
        self.assertEqual(quantities,sorted(set(quantities)))
        newer=Book([(.53,1000)],[(.54,1000)],now,0,now)
        d,err=copy_decision(core.new_account(),i,100.,{c.slug:newer},now)
        self.assertIsNone(err);self.assertAlmostEqual(d.intent.modeled_gross/d.intent.qty,.54)
        too_high=Book([(.55,1000)],[(.56,1000)],now,0,now)
        d,err=copy_decision(core.new_account(),i,100.,{c.slug:too_high},now)
        self.assertIsNone(d);self.assertIn("above",err)
        d,err=copy_decision(core.new_account(),i,.25,{c.slug:b},now)
        self.assertIsNone(d)

    def test_ultra_balanced_small_account_one_contract_with_hard_caps(self):
        from horizon.live_intents import Intent,copy_decision,maximum_debit
        c=Contract("balanced",0,900,100.,True);now=300
        for side in ("UP","DOWN"):
            for price in (.80,.85,.90,.94):
                b=Book([(round(price-.01,2),1000)],[(price,1000)],now,0,now)
                p=core.position(c,side,20,20*price,.1,now,None,core.REVISION)
                i=Intent("Ultra Balanced",core.REVISION,p["id"],c.slug,side,side=="UP",20,price,now,20*price,.1,p)
                books={c.slug:b if side=="UP" else b.opposite()}
                d,err=copy_decision(core.new_account(),i,40.,books,now)
                self.assertIsNone(err);self.assertEqual(d.intent.qty,1)
                self.assertEqual(d.intent.limit,price)
                self.assertLessEqual(maximum_debit(1,price,now),1.)
                for cash in (10.,20.):
                    d,err=copy_decision(core.new_account(),i,cash,books,now)
                    self.assertIsNone(d);self.assertIn("risk budget",err)
                a=core.new_account();a.update(live_initialized=True,peak=42.)
                d,err=copy_decision(a,i,40.,books,now)
                self.assertIsNone(d);self.assertIn("risk budget",err)
                a=core.new_account();a.update(live_initialized=True,peak=44.)
                d,err=copy_decision(a,i,40.,books,now)
                self.assertIsNone(d);self.assertIn("risk budget",err)
                shallow=Book([(round(price-.01,2),3)],[(price,3)],now,0,now)
                d,err=copy_decision(core.new_account(),i,40.,{c.slug:shallow if side=="UP" else shallow.opposite()},now)
                self.assertIsNone(d);self.assertIn("depth",err)
