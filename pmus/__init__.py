"""Polymarket US Bitcoin up/down bot (beta).

A separate program from the Polymarket paper trader. It trades the BTC
5-minute (or 15-minute) Up/Down markets on Polymarket US, the CFTC-regulated
US exchange, through its official REST API.

It runs in DRY RUN by default: it reads real Polymarket US prices and logs the
trades it would make, without placing any. Real orders need the owner's own
API keys in ``secrets.env``, ``PMUS_MODE=live`` and an explicit ``arm`` step
that only the owner runs (see README.md). Hard risk limits apply in every mode.
"""

__version__ = "0.1.0-beta"
