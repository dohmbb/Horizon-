# Horizon-
BTC

Horizon Luxury paper-market dashboard and strategy engine.

Railway service root: `horizon-one`. Install `requirements.txt` using
`requirements.lock.txt` as a constraints file, then start `python -m horizon.app`.
Production requires a persistent PostgreSQL `DATABASE_URL`. Set `HORIZON_WORKER_MODE=auto`
and `POLYMARKET_LIVE_TRADING=0` for paper-only operation. Keep all credentials in
private environment variables; this repository does not contain a ledger or account secrets.

Run tests with `cd horizon-one && python -m unittest discover -s tests`.
