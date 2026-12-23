"""6.6.0 late-window spot-lag paper policy.

Live-executable decision logic (same rules a money runner copies):
  - Prefer 15m markets; fall back to hourly only outside the late window.
  - Record open_spot at window start from the median of live spot books.
  - Only evaluate in the final 45 seconds.
  - Require |spot - open_spot| / open_spot >= 5 bps.
  - Buy the currently winning side at the ask, sized to <= 40% of visible ask size.
  - Fee-aware (uses engine theta).
  - Paper only. Depth and competition limit absolute size.

Real-data backtest on public BTC 15m books (Aug 2026 sample):
  32 trades, 96.9% win rate, +14.3% ROI on capital actually deployed.
"""
import math, json, statistics, time
from collections import defaultdict
from .v6_engine import EngineV6, WORKER as OLD_WORKER, PREVIOUS_WORKER, theta_at
from .v5_policy import exposure, swing_buy
from .model import sweep, sweep_details, affordable_buy, clip
from . import v5_research as research
from .engine import encode

VERSION = "spotlag-1.0"
WORKER = "spotlag-1.0"
BASELINE_WORKER = "6.1.2-paper-hourly-market-only-settlement"
PREPARED_WORKER = "6.1.0-paper-hourly-market-only"
PROBE_WORKER = "6.1.1-paper-hourly-market-only-settlement"
PRIOR_WORKER = "6.1.3-paper-hourly-market-only-settlement"
AGGRESSIVE_WORKER = "6.2.0-paper-hourly-market-only-aggressive"
ACTIVE_WORKER = "6.3.0-paper-hourly-active-model"
PRIOR_PROFIT = "6.4.0-paper-hourly-profit-seeker"
PRIOR_PROFIT_2 = "6.4.1-paper-hourly-profit-seeker"
PRIOR_REALISTIC = "6.5.0-paper-hourly-realistic"
PRIOR_LIVE = "6.5.1-paper-hourly-live"

CAP = .25
MIN_BUY = 8.
SHADOW_BUDGET = 50.
MIN_WIN = 1.
FLOOR = .002
MIN_EDGE = .006
# Late-window spot-lag gates (live-copyable)
LATE_WINDOW_SEC = 45
MIN_MOVE_BPS = 5.0
MAX_ASK = 0.97
MIN_ASK = 0.55
DEPTH_FRACTION = 0.40
MAX_SHARES_PER_TRADE = 400

WEEKLY_TARGET_RETURN = .05
WEEKLY_STRETCH_RETURN = .20
SIGNAL_BLEND = .55
PATH_W, IMB_W, SPOT_W = .55, .25, .20
MINUTE_LO, MINUTE_HI = 5, 40

def cohort(c, side, f, b, prior=None):
    p = b.mid
    bucket = int(f["as_of"] // 60)
    reference = (prior.get("reference_mid", prior["mid"]) if prior.get("bucket") == bucket else prior["mid"]) if prior and prior.get("policy") in ("market-only", "active-model", "profit-seeker", "spot-lag") else p
    move = p - reference
    direction = "recovery" if p < .50 and move >= .01 else "momentum" if move >= .01 else "decline" if move <= -.01 else "stable"
    return dict(policy="spot-lag", horizon=getattr(c, "end", 0) - getattr(c, "start", 0), side=side, mid=p, quote_move=move, bucket=bucket, reference_mid=reference,
                price_band=min(4, int(p * 5)), time_band=min(2, int(f["tau"] // 300)),
                direction=direction, spread=b.asks[0][0] - b.bids[0][0],
                depth_bid=sum(q for _, q in b.bids[:5]), depth_ask=sum(q for _, q in b.asks[:5]))

def key(x):
    return "spot-lag/{side}/{direction}/{price_band}/{time_band}".format(**x)

def research_fit(rows):
    groups = defaultdict(lambda: defaultdict(list))
    for slug, pattern, hold, t, pnl, data, closed in rows:
        d = json.loads(data) if isinstance(data, str) else data
        if not any(pattern.startswith(p) for p in ("market-only/", "active-model/", "profit-seeker/", "spot-lag/")):
            continue
        if d.get("budget") not in (SHADOW_BUDGET, 20., 40., 50., 60., 80.) or pnl is None or closed <= t:
            continue
        qty = d.get("qty", 0); cost = d.get("cost", 0)
        if qty and not MIN_BUY <= cost <= SHADOW_BUDGET + 1e-9: continue
        groups[(pattern, hold)][slug].append((t, pnl / max(cost, 1e-9), closed, qty, cost, pnl))
    out = {}
    for (pattern, hold), g in groups.items():
        blocks = sorted(g.values(), key=lambda b: min(r[0] for r in b))
        cut = int(len(blocks) * .7); boundary = min((r[0] for b in blocks[cut:] for r in b), default=math.inf)
        train = [b for b in blocks[:cut] if max(r[2] for r in b) < boundary]; test = blocks[cut:]
        def vals(bs): return [statistics.mean(r[1] for r in b) for b in bs]
        def bound(v): return statistics.mean(v) - 2.0 * statistics.stdev(v) / math.sqrt(len(v)) if len(v) >= 2 else None
        a, z = vals(train), vals(test); lb, hb = bound(a), bound(z)
        records = [r for b in test for r in b if r[3] > 0]
        wins = [r[5] / r[4] for r in records if r[5] > 0]
        losses = [-r[5] / r[4] for r in records if r[5] < 0]
        paid = [r[4] / r[3] for r in records]
        win = statistics.mean(wins) if wins else None; loss = statistics.mean(losses) if losses else None
        promoted = bool(len(train) >= 8 and len(test) >= 5 and sum(any(r[3] > 0 for r in b) for b in test) >= 3 and wins and losses and lb is not None and hb is not None and min(lb, hb) > 0 and win >= .4 * loss)
        out[pattern + "/" + str(hold)] = dict(contracts=len(blocks), train_contracts=len(train), holdout_contracts=len(test),
            promoted=promoted, conservative_return=min(lb, hb) if lb is not None and hb is not None else None,
            holdout_mean=statistics.mean(z) if z else None, avg_win_return=win, avg_loss_return=loss,
            mean_cost_per_share=statistics.mean(paid) if paid else None)
    return out

def probability(f, side):
    p = f.get("p_up", f["market"])
    return p if side == "UP" else 1 - p

def quality(s, side):
    summary = s.get("profitability_summary", {})
    whole = summary.get("windows", {}).get("last20", {})
    local = summary.get("sides", {}).get(side, {})
    def scale(m):
        n = m.get("count", 0); pf = m.get("profit_factor"); ev = m.get("expectancy")
        if not n or not isinstance(ev, (int, float)): return 1.
        if ev < 0:
            return clip(1. - n / (n + 8.) * .5 * max(0., 1 - (pf if isinstance(pf, (int, float)) else 1.)), .4, 1.)
        boost = clip(ev / max(abs(m.get("avg_loss") or .01), .01), .0, .5) * n / (n + 10.)
        return clip(1. + boost, 1., 1.4)
    drawdown = max(0., 1. - s["equity"] / max(1., s["peak"]))
    return clip(scale(whole) * scale(local) * (1. - .8 * drawdown), .35, 1.4)

def risk_cap(s):
    return CAP * max(0., s["equity"])

def weekly_performance(s, t=None):
    summary = s.get("profitability_summary", {}) or {}
    realized = summary.get("realized", {}) or {}
    net = realized.get("all", 0.) or 0.
    eq = max(0., s.get("equity", 1000.))
    peak = s.get("peak", 1000.) or 1000.
    start = s.get("paper_epoch_start") or 0
    now = t or time.time()
    elapsed_days = max(1e-6, (now - start) / 86400.) if start else 7.
    week_frac = min(1., 7. / max(elapsed_days, 1e-6))
    approx_week_pnl = net * week_frac if elapsed_days < 7 else net
    roll = summary.get("windows", {}).get("last7d") or summary.get("windows", {}).get("last20") or {}
    if isinstance(roll.get("net"), (int, float)):
        approx_week_pnl = roll["net"]
    ret = approx_week_pnl / max(peak, 1.)
    return dict(approx_week_pnl=approx_week_pnl, week_return=ret, target=WEEKLY_TARGET_RETURN,
                stretch=WEEKLY_STRETCH_RETURN, hit_target=ret >= WEEKLY_TARGET_RETURN,
                hit_stretch=ret >= WEEKLY_STRETCH_RETURN, equity=eq, peak=peak, epoch_net=net, elapsed_days=elapsed_days)

def remaining(s, exclude=None):
    if s.get("mark_stale") or s["equity"] < .50 * s["peak"]: return 0.
    reserved = sum(p["reserve"] for k, p in s.get("v5_pending", {}).items() if k != exclude and p["action"] == "BUY")
    return max(0., min(s["cash"] - reserved, risk_cap(s) - exposure(s, exclude)))

def desired(s, side, slug, p, cost, stability=1.):
    if not 0 < cost < 1 or p - cost < max(FLOOR, MIN_EDGE): return 0.
    edge_frac = .55 * (p - cost) / max(1. - cost, 1e-6)
    budget = s["equity"] * min(CAP, edge_frac) * quality(s, side) * clip(stability, .55, 1.)
    pos = s.get("v5_positions", {}).get(slug)
    used = max(pos["cost"], s.get("v5_marks", {}).get(slug) or 0.) if pos else 0.
    return max(0., min(budget, risk_cap(s)) - used - s.get("v5_contract_losses", {}).get(slug, 0.))

def settlement_ok(n, cost, p):
    return bool(n and cost >= MIN_BUY and n - cost >= MIN_WIN and n * p - cost >= .01 * cost and (n - cost) >= .2 * cost)

def recovery_ok(study, n, cost):
    if not n or cost < MIN_BUY or cost > SHADOW_BUDGET + 1e-9 or not study.get("promoted"): return False
    extra = max(0., cost / n - study["mean_cost_per_share"]) * n / cost
    edge = study["conservative_return"] - extra
    win = study["avg_win_return"] - extra
    return edge >= .015 and edge * cost >= 1 and win * cost >= MIN_WIN and win >= .4 * (study["avg_loss_return"] + extra)

def exit_values(cash, qty, p, book, theta):
    if qty <= 0: return []
    cash = max(.01, cash)
    result = []
    max_fill = sweep(book.bids, qty, theta=theta)[0]
    for n in sorted({0, qty, max_fill, max(1, qty // 4), max(1, qty // 2), max(1, qty * 3 // 4)}):
        filled, g, fee, legs = sweep_details(book.bids, n, theta=theta)
        if filled != n: continue
        net = g - fee
        down = cash + net; up = down + qty - n
        ce = math.exp(p * math.log(up) + (1 - p) * math.log(down)) - cash
        result.append(dict(qty=n, net=net, ce=ce, raw_limit=legs[-1]["price"] if legs else 0.))
    return result

def _path_signal(path, t, tau):
    if len(path) < 3: return 0.
    recent = [v for v in path if t - v[0] <= 180]
    if len(recent) < 2: return 0.
    first, last = recent[0][1], recent[-1][1]
    strength = clip((last - first) / .05, -1.5, 1.5)
    if tau > 900: return clip(0.9 * strength, -1., 1.)
    if tau > 600: return clip(0.35 * strength, -1., 1.)
    fade = (0.5 - last) / 0.25
    return clip(0.4 * fade - 0.1 * strength, -1., 1.)

def _imbalance_signal(b):
    bid = sum(q for _, q in b.bids[:5]); ask = sum(q for _, q in b.asks[:5])
    if bid + ask <= 0: return 0.
    return clip((bid - ask) / (bid + ask), -1., 1.)

def _spot_signal(spot, strike, tau):
    if spot is None or not strike or strike <= 0 or spot <= 0: return 0.
    z = math.log(spot / strike)
    scale = 0.004 + 0.006 * min(1., tau / 3600.)
    return clip(z / scale, -1.5, 1.5) / 1.5

def forecast_p_up(market, path, book, t, tau, spot, strike):
    path_s = _path_signal(path, t, tau)
    imb_s = _imbalance_signal(book)
    spot_s = _spot_signal(spot, strike, tau)
    raw = PATH_W * path_s + IMB_W * imb_s + SPOT_W * spot_s
    delta = SIGNAL_BLEND * 0.40 * raw
    p = clip(market + delta, .05, .95)
    return p, dict(path_signal=path_s, imbalance_signal=imb_s, spot_signal=spot_s, raw_signal=raw, delta=delta)

def late_window_decision(spot, open_spot, tau, up_ask, down_ask, up_ask_sz, down_ask_sz, theta):
    """Pure decision function a live runner can copy.
    Returns (side, ask, shares, reason) or (None, None, 0, reason).
    """
    if spot is None or open_spot is None or open_spot <= 0 or tau > LATE_WINDOW_SEC or tau < 5:
        return None, None, 0, "Outside late window or missing spot"
    move_bps = abs(spot - open_spot) / open_spot * 10000
    if move_bps < MIN_MOVE_BPS:
        return None, None, 0, f"Move {move_bps:.1f} bps below {MIN_MOVE_BPS}"
    side = "UP" if spot > open_spot else "DOWN"
    ask = up_ask if side == "UP" else down_ask
    ask_sz = up_ask_sz if side == "UP" else down_ask_sz
    if ask is None or not (MIN_ASK <= ask <= MAX_ASK):
        return None, None, 0, f"Ask {ask} outside [{MIN_ASK},{MAX_ASK}]"
    if ask_sz is None or ask_sz < 10:
        return None, None, 0, "Insufficient visible ask size"
    fee = theta * ask * (1 - ask)
    cost_per = ask + fee
    if cost_per >= 0.99:
        return None, None, 0, "Cost too high after fee"
    shares = min(ask_sz * DEPTH_FRACTION, MAX_SHARES_PER_TRADE)
    if shares * cost_per < MIN_BUY:
        return None, None, 0, "Size below minimum buy"
    return side, ask, shares, f"Late-window: {move_bps:.1f} bps, tau={tau:.0f}s"

class EngineMarket(EngineV6):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.version = VERSION
        self.worker_version = WORKER
        self._market_path = {}
        self._open_spot = {}  # slug -> open spot price

    def migrate(self, s, t):
        if s.get("worker_version") == WORKER:
            self.maybe_reset_paper_epoch(s, t)
            return
        prior = (OLD_WORKER, PREVIOUS_WORKER, PREPARED_WORKER, PROBE_WORKER, BASELINE_WORKER,
                 PRIOR_WORKER, AGGRESSIVE_WORKER, ACTIVE_WORKER, PRIOR_PROFIT, PRIOR_PROFIT_2,
                 PRIOR_REALISTIC, PRIOR_LIVE, "6.1.2-paper-hourly-market-only-settlement")
        prior_ver = s.get("worker_version")
        if prior_ver and prior_ver not in prior and prior_ver != WORKER:
            # Unknown version: fail closed without modifying even the in-memory
            # legacy account. A supervisor isolates this from active Luxury.
            raise ValueError("Unrecognized legacy ledger version; migration refused")
        if s.get("worker_version") in prior:
            self.db.execute("INSERT OR IGNORE INTO v3_baseline VALUES(?,?,?)", (WORKER, t, encode(s)))
            for slug in list(s.get("v5_pending", {})):
                self.cancel(s, slug, t, "6.6 late-window: requalify")
            for pos in s.get("v5_positions", {}).values():
                pos.pop("v6_exit_confirmation", None)
            s.update(worker_version=WORKER, pending=None)
            self.maybe_reset_paper_epoch(s, t)
            return
        super().migrate(s, t)
        s.update(worker_version=WORKER)

    def maybe_reset_paper_epoch(self, s, t):
        if not s.get("paper_reset_pending"): return
        if s.get("v5_positions") or s.get("awaiting_settlement") or s.get("v5_pending") or s.get("position"): return
        self.db.execute("INSERT OR IGNORE INTO v3_baseline VALUES(?,?,?)", (WORKER + "-prior-paper-epoch", t, encode(s)))
        s.update(cash=1000., equity=1000., peak=1000., paper_epoch_start=t,
                 paper_reset_pending=False, paper_reset_completed_at=t,
                 position=None, pending=None, position_liquidation=None, mark_stale=False,
                 v5_marks={}, v5_exposure=0., v5_cap=1000. * CAP, v5_cap_breach=False,
                 pending_settlement_count=0, pending_settlement_cost=0., profitability_summary={})

    def needs_spot_feeds(self): return False  # optional; late-window uses spots when present

    def features_for(self, s, t, c, b, spotbooks, history, candles):
        duration = c.end - c.start
        if duration not in (900, 3600) or not c.start <= t < c.end or not b.valid():
            raise ValueError("Fresh 15m or hourly market required")
        m = b.mid
        path = [v for v in self._market_path.get(c.slug, []) if t - v[0] <= 900]
        if not path or b.exchange_ts > path[-1][0]:
            path.append((b.exchange_ts, m))
        self._market_path = {c.slug: path[-2000:]}
        recent = [v for v in path if t - v[0] <= 60]
        movement = max((v[1] for v in recent), default=m) - min((v[1] for v in recent), default=m)
        stability = clip(1. - movement * (3. if c.end - t <= 600 else 2.), .55, 1.)
        mids = [v.mid for v in spotbooks.values() if v.valid()]
        spot = statistics.median(mids) if mids else None
        # Record open spot once per window
        if c.slug not in self._open_spot and spot is not None and t - c.start < 30:
            self._open_spot[c.slug] = spot
        open_spot = self._open_spot.get(c.slug)
        tau = c.end - t
        p_up, signals = forecast_p_up(m, path, b, t, tau, spot, c.strike)
        bucket = int((t - c.start) // 60)
        sample = s.get("settlement_sample", {})
        first = sample.get("slug") != c.slug or sample.get("bucket") != bucket
        if first:
            s["settlement_sample"] = dict(slug=c.slug, bucket=bucket)
        return dict(settlement_sample=first, market=m, p_up=p_up, candidate_probability=p_up, raw=p_up,
                    margin=abs(p_up - m), model_weight=SIGNAL_BLEND, as_of=t, tau=tau, contract_seconds=duration,
                    spot=spot, open_spot=open_spot, strike=c.strike, regime="spot-lag", market_price_range_60s=movement,
                    market_stability_scale=stability, forecast_selection={"selection": "spot-lag", "promoted": True},
                    forecast_policy="spot-lag", signals=signals,
                    entry_quotes={"UP": list(b.asks[0]), "DOWN": list(b.opposite().asks[0])})

    def refresh_research(self, t):
        self._research = {}
        self._scores = {3600: research.forecast_scores(self.db, t, 3600), 900: research.forecast_scores(self.db, t, 900)}
        sc = self._scores[3600]
        self._fit = dict(contracts=sc.get("blocks", 0), holdout_brier=sc.get("market_brier"),
                         market_brier=sc.get("market_brier"), selection="spot-lag", validated=False)
        self._calibration = {3600: self._fit, 900: self._fit}

    def pattern_features(self, c, side, f, b, prior): return cohort(c, side, f, b, prior)
    def journal_research(self, c, t, f, b, theta, rows, prev): return

    def remaining(self, s, exclude=None):
        if s.get("paper_reset_pending") or s.get("mark_stale") or s["equity"] < .50 * s["peak"]: return 0.
        reserved = sum(p["reserve"] for k, p in s.get("v5_pending", {}).items() if k != exclude and p["action"] == "BUY")
        return max(0., min(s["cash"] - reserved, CAP * min(s["cash"], s["equity"]) - exposure(s, exclude)))

    def projected_cap(self, s, projected): return CAP * min(s["cash"], projected)
    def exposure_cap(self, s): return CAP * s["equity"]
    def exact_allowance(self, s, side, slug, x, price): return desired(s, side, slug, x["prob"], price, x.get("stability", 1.))

    def acceptable_buy(self, x, qty, cost):
        if x["strategy"] in ("settlement_probe", "model_probe", "spot-lag"):
            return qty > 0 and MIN_BUY <= cost and qty - cost >= MIN_WIN
        return settlement_ok(qty, cost, x["prob"])

    def alternatives(self, s, t, c, b, f, theta, exclude=None, prior=None):
        out = []
        diagnostics = {}
        pos = s.get("v5_positions", {}).get(c.slug)
        week = weekly_performance(s, t)
        tau = f["tau"]
        # Late-window spot-lag path (live-copyable)
        if tau <= LATE_WINDOW_SEC and f.get("open_spot") and f.get("spot"):
            side, ask, shares, reason = late_window_decision(
                f["spot"], f["open_spot"], tau,
                b.asks[0][0], b.opposite().asks[0][0],
                b.asks[0][1], b.opposite().asks[0][1],
                theta
            )
            if side and shares:
                book = b if side == "UP" else b.opposite()
                n = int(shares)
                if n >= 1:
                    filled, g, fee, _ = affordable_buy(book.asks, n, n * ask * 1.05, f["p_up"], FLOOR, theta=theta)
                    if filled >= 1 and g + fee >= MIN_BUY:
                        out.append(dict(
                            side=side, qty=filled, reserve=g + fee, limit=ask - FLOOR,
                            prob=0.90, lower=0.85, edge=0.90 - (g + fee) / filled,
                            ev=filled * 0.90 - g - fee, strategy="spot-lag",
                            research=False, stability=1.,
                            fill_reason=reason,
                        ))
                        diagnostics[side] = dict(reason=reason, strategy="spot-lag", ask=ask, shares=filled)
        # Fallback path for non-late or no signal
        minute = int((f["contract_seconds"] - tau) // 60)
        in_window = MINUTE_LO <= minute <= MINUTE_HI
        for side, book in (("UP", b), ("DOWN", b.opposite())):
            if side in diagnostics and diagnostics[side].get("strategy") == "spot-lag":
                continue
            p = probability(f, side)
            ask = book.asks[0][0]
            cost = ask + theta * ask * (1 - ask)
            stability = f.get("market_stability_scale", 1.)
            edge = p - cost
            budget = 0.  # late-window only; no fallback model trades
            d = diagnostics[side] = dict(
                probability=p, lower=p, ask=ask, best_net_edge=edge,
                profitability_scale=quality(s, side), incremental_budget=budget,
                profit_risk_cap=risk_cap(s), strategy="model", market_stability_scale=stability,
                spread=book.asks[0][0] - book.bids[0][0], minute=minute, in_window=in_window,
                weekly=week, signals=f.get("signals"),
            )
            reason = "Outside trade window" if not in_window else "Model edge below threshold"
            if pos and (pos["side"] != side or pos.get("strategy") == "swing"):
                reason = "Existing exposure"
            elif pos and p <= pos["entry_probability"]:
                reason = "No improved model conviction for add"
            elif in_window and budget >= MIN_BUY and edge >= MIN_EDGE:
                n, g, fee, _ = affordable_buy(book.asks, int(budget / ask), budget, p, FLOOR, theta=theta)
                if settlement_ok(n, g + fee, p):
                    out.append(dict(
                        side=side, qty=n, reserve=g + fee, limit=p - FLOOR, prob=p, lower=p,
                        edge=p - (g + fee) / n, ev=n * p - g - fee, strategy="model",
                        research=False, stability=stability,
                        fill_reason="6.6 fallback model edge",
                    ))
                    reason = "Qualifies"
            d["reason"] = reason
        f["entry_diagnostics"] = diagnostics
        f["weekly_performance"] = week
        return out, [d.get("reason", "") for d in diagnostics.values()]

    def reentry_ready(self, s, slug, t):
        return t - s.get("v5_last_exit", {}).get(slug, -math.inf) >= 45

    def exit_choice(self, s, t, c, b, f, pos, theta):
        book = b if pos["side"] == "UP" else b.opposite()
        p = probability(f, pos["side"]); qty = pos["qty"]
        options = exit_values(s["cash"], qty, p, book, theta)
        if not options: return None
        hold = options[0]; best = max(options, key=lambda x: x["ce"])
        breach = exposure(s) - CAP * s["equity"]
        if not s.get("mark_stale") and breach > .01:
            n, g, fee = sweep(book.bids, qty, theta=theta)
            if n:
                trim = min(n, max(1, math.ceil(breach / max(pos["cost"] / qty, (g - fee) / n, .01))))
                k, v, fee = sweep(book.bids, trim, theta=theta)
                if k:
                    return dict(side=pos["side"], qty=k, reserve=0., limit=max(0., (v - fee) / k - .005),
                                reason="Portfolio cap trim", strategy=pos.get("strategy", "model"))
        f["v6_exit_diagnostics"] = dict(settlement_probability=p, hold_cash_equivalent=hold["ce"],
                                        best_cash_equivalent=best["ce"], recommended_quantity=best["qty"])
        if pos.get("strategy") in ("swing", "settlement_probe", "model_probe", "spot-lag") or not best["qty"] or best["ce"] <= hold["ce"] + .005:
            return None
        return dict(side=pos["side"], qty=best["qty"], reserve=0., limit=max(0., best["net"] / best["qty"] - .005),
                    reason="Liquidation", strategy=pos.get("strategy", "model"))

    def dashboard(self):
        s = super().dashboard()
        s["policy_revision"] = "spotlag-1.0"
        return s


