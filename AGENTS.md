# Agent instructions: Polymarket US bot (beta)

This is a real-money-capable trading program. These rules bind every coding agent.

## Absolute rules

- **Agents never arm real money, never set `PMUS_MODE=live` or
  `PMUS_XPAIR=live`, and never run `python -m pmus arm`, `arm-xpair` or
  `resume`.** The owner does those, in person.
- **Agents never read, print, request, store or type API keys.** They live only
  in the owner's `secrets.env`. Don't open that file.
- **Agents never place, modify or cancel real orders**, including "test" orders.
- Never raise a hard ceiling in `pmus/config.py` (`_NUMERIC`) or loosen a check
  in `pmus/risk.py` / `pmus/executor.py` without the owner asking for that
  specific change, and say plainly what it allows.
- Only the CFTC-regulated Polymarket US API (`api.polymarket.us`,
  `gateway.polymarket.us`), plus, for strategy 24 only (`pmus/xpair.py`,
  `pmus/kalshi.py`; the owner asked for it on 2026-12-15), Kalshi's official API
  (`api.elections.kalshi.com/trade-api/v2`). The Kalshi key lives only in the
  owner's `secrets.env` and key file, and the same key rules apply: don't open
  either file. Two read-only exceptions: `pmus/explore.py` and, since
  2026-12-16, `leadtest/leadtest.py` may read Kalshi's public market data from
  that API for their simulations, with no key and no orders. Never route around geographic restrictions.
- Dry run stays the default. Nothing may make the status page able to arm or
  resume.

## Working on it

- Pure standard library except `cryptography` (signing, live only).
- Tests: `python -m pytest tests`. Every change to money handling needs a test.
- Keep this program separate from the paper trader (`polymarket_bot/`,
  `polymarket_exec/` on the other branch): no imports across them, separate
  folder, database and port.
