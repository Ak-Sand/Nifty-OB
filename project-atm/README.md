# Project ATM — Automated Trading Machine

Delta Exchange India BTC options credit-spread factory (~2-week expiry).

## Quick start (paper)

```bash
cd project-atm
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # DRY_RUN=true by default
python main.py --once --force
```

Run the continuous loop:

```bash
python main.py
```

## Safety

- `DRY_RUN=true` by default — no live orders
- Only defined-risk credit spreads
- Wing bought before short sold
- Kill switch on drawdown

## Live (later)

Set Delta India keys in `.env`, `DRY_RUN=false`, `DELTA_ENV=india` or `testnet`, then tell the Principal `arm live`.
