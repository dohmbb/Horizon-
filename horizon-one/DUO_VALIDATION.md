# Horizon Duo experimental review
Opt-in only: set HORIZON_DUO_ONLY=1 on an isolated staging deployment AFTER
confirming both existing live runners are off and there are no real positions or
outstanding orders requiring management. The default production path is unchanged.
Do not enable this flag on a live-order deployment before explicit review.

Two separate $50 paper accounts, $10 minimum **requested gross** order and
$12.50 max all-in spend, one filled entry per 15-minute contract per model.
Orders use whole contracts, best-ask limit, at most 10% of displayed best-ask
depth at decision, and fee-rounded costs (no rebates). A real IOC may fill
less than requested, including less than $10; partial quantities are retained.
Both purchase and scalp exit are projected from the first distinct observed
stream quote at/after estimated arrival, with a two-second evidence window.
No simulation without recent read-only transport latency measurements.
The RTT/2 arrival assumption omits actual matching-engine latency; the
observed post-arrival quote is not an actual exchange fill. Displayed depth
may disappear. Missing evidence, misses and partial fills are tracked; actual
real-world fill parity requires validation, not a guarantee. No order API
calls in Duo validation mode. Quant can select either side if its probability
minus total unit cost presents an experimental edge. The scalper's stop is
a trigger, not a promised execution price; losses can exceed the trigger.

Old paper accounts are retired in Duo mode; inherited positions are resolved
against the official outcome, and their history remains in the existing ledger.

The probability estimator uses fresh public BTC/USD spot order books, independent
of any binary price. Settlement averaging is approximated with a causal spot
proxy, not the official BRTI samples. The model is deliberately marked
uncalibrated. Scores use official outcomes and fixed-time forecast snapshots,
with a no-drift baseline for paired comparison. No historical performance
or profitability is claimed.

Fast overlay uses the existing spot and 15-minute stream connections in a
dedicated 100 ms reader thread with no DB access. Browser uses a single
long-poll request, waiting for a new sequence rather than fixed polling delays.
Ledger updates are published only after durable storage. Market and spot
ages are separate; aged venue quotes (2–8s) can be displayed with a warning,
but paper orders require market quotes at most 2s old. Stale, missing, wrong
or expired market/spot data suppresses probabilities. Browser estimates
transport RTT excluding server wait, not actual one-way latency.
Benchmark the deployed overlay before relying on it. Price lines are BTC spot
proxies, not official BRTI charts. Current published site's existing feed
latency is not the new overlay latency.

Focused test: cd horizon-one && python -m unittest discover -s tests -p test_duo.py -v
Full suite: cd horizon-one && python -m unittest discover -s tests

## Opening prediction and movement risk
The dedicated fast reader records the first valid independent UP/DOWN settlement
forecast in the first 15 seconds of a verified 15-minute window. That side and
initial probability remain fixed. A separate live conditional probability for
that SAME side is taken from the latest independently estimated settlement
probabilities. No guess is manufactured for an unobserved opening or for a
window already underway when the feature starts. Observed openings lacking a
usable forecast count as missed and are excluded from the correct/incorrect
denominator. Predictions do not create orders, spend paper cash, or produce P&L.
The committed ledger retains unresolved opening picks, cumulative head-to-head
wins/losses and missed openings, and recent resolved picks. Outcomes are scored
exactly once against official settlement. Win rate is directional accuracy,
not a profitability claim.

The risk meter divides a model-based excursion probability (0–1) into a 0–10
scale. The excursion is either direction by 0.05% of the current spot proxy
during the next 60 seconds or time remaining, whichever is shorter. The
Brownian volatility proxy is experimental and not an empirical frequency.
