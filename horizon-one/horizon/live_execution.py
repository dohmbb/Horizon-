"""Authenticated US execution, separate from the paper runner. No automatic retries of POST."""
import json,math,os,re
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request,build_opener
from urllib.error import HTTPError,URLError
from .live_account import HOST,BALANCES,NoRedirect,auth_headers,CredentialFormatError

def safe_failure(ex):
    # Never publish exception bodies, payloads, credentials or account values.
    if isinstance(ex,CredentialFormatError):return str(ex)
    if isinstance(ex,HTTPError):
        if ex.code in (401,403):return f"Account API authentication or permission denied (HTTP {ex.code})"
        return f"Account API request failed (HTTP {ex.code})"
    if isinstance(ex,(URLError,TimeoutError)):return "Account API connection failed or timed out"
    if isinstance(ex,InventoryError):return str(ex)
    return "Live account or execution check failed"

class InventoryError(ValueError):pass

TERMINAL={"ORDER_STATE_FILLED","ORDER_STATE_CANCELED","ORDER_STATE_CANCELLED","ORDER_STATE_EXPIRED","ORDER_STATE_REJECTED"}
def number(value):
    if isinstance(value,dict):value=value["value"]
    if isinstance(value,bool):raise ValueError("Invalid number")
    n=float(value)
    if not math.isfinite(n):raise ValueError("Nonfinite value")
    return n

class Venue:
    def __init__(self,env=None,transport=None):
        self.env=os.environ if env is None else env
        self.transport=transport or build_opener(NoRedirect()).open
        self._pool=None
    def request(self,method,path,body=None):
        if method=="POST" and (path!="/v1/orders" or self.env.get("POLYMARKET_LIVE_TRADING")!="1"):
            raise ValueError("Live execution interlock disabled")
        if method!="POST" and (method!="GET" or not (path in (BALANCES,"/v1/portfolio/positions","/v1/orders/open") or re.fullmatch(r"/v[12]/order/[A-Za-z0-9_-]+",path))):
            raise ValueError("Unexpected endpoint")
        headers=auth_headers(self.env.get("POLYMARKET_US_KEY_ID",""),self.env.get("POLYMARKET_US_SECRET_KEY",""),method,path)
        req=Request(HOST+path,data=json.dumps(body).encode() if body is not None else None,headers=headers,method=method)
        with self.transport(req,timeout=5) as response:return json.loads(response.read(2_000_001))
    def snapshot(self):
        # Reuse workers, not account data. All three authenticated GETs remain
        # fresh on every evaluation; results must all complete before proceeding.
        if self._pool is None:self._pool=ThreadPoolExecutor(max_workers=3,thread_name_prefix="venue-read")
        balance=self._pool.submit(self.request,"GET",BALANCES)
        position=self._pool.submit(self.request,"GET","/v1/portfolio/positions")
        opened=self._pool.submit(self.request,"GET","/v1/orders/open")
        try:balances=balance.result()["balances"];p=position.result();orders=opened.result()["orders"]
        finally:
            # No overlap with an abandoned snapshot on error.
            from concurrent.futures import wait
            wait((balance,position,opened))
        cash=number(next(row["buyingPower"] for row in balances if row["currency"]=="USD"))
        if p.get("eof") is not True:raise InventoryError("Account inventory response incomplete; cannot verify positions")
        positions={slug:number(row["netPosition"]) for slug,row in p["positions"].items() if not row.get("expired",False) and number(row["netPosition"])!=0}
        if not isinstance(orders,list) or cash<0:raise InventoryError("Account balance or open-order response invalid")
        return cash,positions,orders
    def close(self):
        if self._pool is not None:self._pool.shutdown(wait=False,cancel_futures=True);self._pool=None
    def submit(self,intent):
        # Floor to a venue tick in side-price terms, never worse than the intended limit.
        action=getattr(intent,"action","BUY")
        if action not in ("BUY","SELL"):raise ValueError("Invalid order action")
        limit=Decimal(str(intent.limit)).quantize(Decimal(".01"),rounding=ROUND_CEILING if action=="SELL" else ROUND_FLOOR)
        if not 0<limit<1:raise ValueError("Invalid order limit")
        yes=limit if intent.yes_side else 1-limit
        return self.request("POST","/v1/orders",{"marketSlug":intent.market_slug,"intent":"ORDER_INTENT_"+action+("_LONG" if intent.yes_side else "_SHORT"),"type":"ORDER_TYPE_LIMIT","price":{"value":str(yes),"currency":"USD"},"quantity":intent.qty,"tif":"TIME_IN_FORCE_FILL_OR_KILL" if getattr(intent,"full_fill_only",False) else "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL","synchronousExecution":True,"maxBlockTime":"2","manualOrderIndicator":"MANUAL_ORDER_INDICATOR_AUTOMATIC"})
    def order(self,order_id,version=1):
        if version not in (1,2):raise ValueError("Unsupported lookup version")
        return self.request("GET",f"/v{version}/order/"+order_id)["order"]

def terminal(order,intent,order_id):
    if order.get("id")!=order_id or order.get("marketSlug")!=intent.market_slug:raise ValueError("Order identity mismatch")
    if order.get("state") not in TERMINAL:return None
    q=number(order["cumQuantity"])
    # Fractional executions can occur even when the requested quantity is whole.
    # Preserve the exchange-reported amount for Momentum's actual ledger only.
    if not 0<=q<=intent.qty:raise ValueError("Fill quantity exceeds order or is negative")
    if q!=int(q) and not getattr(intent,"accept_fractional_fills",False):raise ValueError("Invalid fill quantity")
    if order.get("state")=="ORDER_STATE_FILLED" and q!=intent.qty:raise ValueError("Inconsistent filled state")
    if q==0:return dict(qty=0,gross=0.,fee=0.)
    p=number(order["avgPx"]);p=p if intent.yes_side else 1-p
    fee=number(order["commissionNotionalTotalCollected"])
    if not 0<p<1 or (p<intent.limit-1e-8 if getattr(intent,"action","BUY")=="SELL" else p>intent.limit+1e-8) or fee<0:raise ValueError("Invalid fill prices")
    return dict(qty=int(q) if q==int(q) else q,gross=q*p,fee=fee)



def synchronous_terminal(response,intent,order_id):
    """Use the exchange's terminal cumulative order report in the synchronous
    create response when present. Never infer a fill from an acknowledgement."""
    executions=response.get("executions")
    if not isinstance(executions,list):return None
    results=[]
    for event in executions:
        if not isinstance(event,dict):continue
        order=event.get("order")
        if not isinstance(order,dict) or order.get("id")!=order_id or order.get("marketSlug")!=intent.market_slug:continue
        result=terminal(order,intent,order_id)
        if result is not None:results.append(result)
    if not results:return None
    if any(r!=results[0] for r in results):raise ValueError("Conflicting terminal execution reports")
    return results[0]
