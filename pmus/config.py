"""Settings, read from the app folder's config.env and secrets.env.

Every setting has a safe default and a hard ceiling that a config file can't
exceed (raising a ceiling is a code change, on purpose). Secrets are read only
in live mode and never printed: ``Settings`` masks them in ``repr``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

APP_DIR_NAME = "PolymarketUSBot"


def app_home() -> Path:
    """%LOCALAPPDATA%\\PolymarketUSBot on Windows, ~/.polymarket-us-bot elsewhere."""
    override = os.environ.get("PMUS_HOME")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / APP_DIR_NAME
    return Path.home() / ".polymarket-us-bot"


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; # comments and blank lines ignored; quotes stripped."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


# name: (default, minimum, hard ceiling)
_NUMERIC: dict[str, tuple[float, float, float]] = {
    "shares": (5.0, 1.0, 50.0),               # contracts per trade
    "max_trade_usd": (5.0, 0.5, 50.0),        # cost cap per trade (before fee)
    "daily_loss_limit_usd": (15.0, 1.0, 200.0),
    "max_trades_per_day": (60.0, 1.0, 300.0),
    "max_consecutive_losses": (6.0, 1.0, 50.0),
    "edge_min": (0.04, 0.01, 0.50),           # chance - price - fee, per share
    "edge_max": (0.50, 0.05, 1.00),           # bigger "edges" mean stale data
    "slippage": (0.02, 0.0, 0.05),            # pay up to this much above the quote, edge permitting
    "price_min": (0.50, 0.01, 0.99),
    "price_max": (0.95, 0.01, 0.99),
    "min_seconds_left": (60.0, 30.0, 600.0),  # no new trades closer to the end
    "fee_rate": (0.0695, 0.0, 0.25),          # Polymarket US taker: rate*C*p*(1-p)
    "basis_usd": (4.0, 0.0, 100.0),           # BRTI vs our exchange-median spread
    "max_spot_spread_usd": (50.0, 1.0, 500.0),  # beyond $30 the extra widens the model's uncertainty
    "poll_seconds": (1.0, 1.0, 30.0),
    # copy_terry + late calls only: how often to read Terry's site while a late
    # call can still come (owner asked for 0.1 s, 2026-12-12).
    "terry_poll_seconds": (1.0, 0.1, 10.0),         # 2 s until 2026-12-09 (live Bitcoin prices made 1 s cheap)
    "maker_take_seconds": (90.0, 60.0, 600.0),  # hybrid: resting order until this many seconds are left
    "maker_edge_min": (0.04, 0.01, 0.50),     # hybrid: chance - bid (makers pay no fee)
    "paper_start_usd": (500.0, 1.0, 1_000_000.0),
    "min_cash_reserve_usd": (5.0, 0.0, 100_000.0),  # owner lowered it from $20 (2026-12-08)
    "stop_below_usd": (15.0, 0.0, 100_000.0),  # live: halt once the account is worth this or less (owner, 2026-12-09)
    "port": (7870.0, 1024.0, 65535.0),
}

MODES = ("dry_run", "live")
# taker = buy at the ask (immediate-or-cancel); hybrid = rest a buy at the bid
# (no fee) early in the window, buy at the ask late if the edge still clears.
ENTRIES = ("taker", "hybrid")
# own = the bot's own model; copy_paper = follow the practice bot's picks
# (copy_signal.py). Fallback when there's no pick to copy: skip, or own.
STRATEGIES = ("copy_terry", "copy_paper", "own")
COPY_FALLBACKS = ("skip", "own")
TIMEFRAMES = {"5m": 300, "15m": 900}


@dataclass(frozen=True)
class Settings:
    mode: str = "dry_run"
    timeframe: str = "5m"
    shares: float = 5.0
    max_trade_usd: float = 5.0
    daily_loss_limit_usd: float = 15.0
    max_trades_per_day: float = 60.0
    max_consecutive_losses: float = 6.0
    edge_min: float = 0.04
    edge_max: float = 0.50
    slippage: float = 0.02
    price_min: float = 0.50
    price_max: float = 0.95
    min_seconds_left: float = 60.0
    fee_rate: float = 0.0695
    basis_usd: float = 4.0
    max_spot_spread_usd: float = 50.0
    poll_seconds: float = 1.0
    terry_poll_seconds: float = 1.0
    maker_take_seconds: float = 90.0
    maker_edge_min: float = 0.04
    paper_start_usd: float = 500.0
    min_cash_reserve_usd: float = 5.0
    stop_below_usd: float = 15.0
    port: float = 7870.0
    allow_down: bool = True
    price_streams: bool = True
    entry: str = "taker"
    strategy: str = "copy_terry"
    # Idea 22 (owner's choice, 2026-12-12): with copy_terry, buy only when
    # Bitcoin moved Terry's way in the 30 s before the bot saw his call.
    terry_need_move: bool = True
    # Idea 14 (owner's choice, 2026-12-12): with copy_terry, buy only when
    # Terry's first call was seen with TERRY_LATE_SECONDS or less left.
    terry_late_only: bool = False
    copy_fallback: str = "skip"
    paper_url: str = "http://127.0.0.1:7860/api/simple"
    key_id: str = field(default="", repr=False)
    secret_key: str = field(default="", repr=False)
    home: Path = field(default_factory=app_home)

    @property
    def window_seconds(self) -> int:
        return TIMEFRAMES[self.timeframe]

    @property
    def live(self) -> bool:
        return self.mode == "live"

    @property
    def has_keys(self) -> bool:
        return bool(self.key_id and self.secret_key)

    @property
    def db_path(self) -> Path:
        return self.home / "data" / "pmus.db"

    def public_dict(self) -> dict[str, Any]:
        """Everything except secrets, for the status page and logs."""
        out = {}
        for f in fields(self):
            if f.name in ("key_id", "secret_key"):
                continue
            value = getattr(self, f.name)
            out[f.name] = str(value) if isinstance(value, Path) else value
        out["has_keys"] = self.has_keys
        return out


def _number(name: str, raw: str | None, errors: list[str]) -> float:
    default, low, high = _NUMERIC[name]
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        errors.append(f"{name.upper()} must be a number (got {raw!r}); using {default}.")
        return default
    if not low <= value <= high:
        clipped = min(max(value, low), high)
        errors.append(f"{name.upper()}={value} is outside {low}..{high}; using {clipped}.")
        return clipped
    return value


def load(home: Path | None = None, environ: dict[str, str] | None = None) -> tuple[Settings, list[str]]:
    """Settings from config.env (+ secrets.env in live mode) and PMUS_* env vars.

    Returns the settings and a list of plain-English problems (bad values are
    replaced by safe ones, never silently accepted).
    """
    home = home or app_home()
    env = dict(read_env_file(home / "config.env"))
    for key, value in (environ if environ is not None else os.environ).items():
        if key.startswith("PMUS_"):
            env[key] = value
    errors: list[str] = []
    values: dict[str, Any] = {}
    for name in _NUMERIC:
        values[name] = _number(name, env.get(f"PMUS_{name.upper()}"), errors)
    mode = env.get("PMUS_MODE", "dry_run").strip().lower()
    if mode not in MODES:
        errors.append(f"PMUS_MODE must be dry_run or live (got {mode!r}); using dry_run.")
        mode = "dry_run"
    timeframe = env.get("PMUS_TIMEFRAME", "5m").strip().lower()
    if timeframe not in TIMEFRAMES:
        errors.append(f"PMUS_TIMEFRAME must be 5m or 15m (got {timeframe!r}); using 5m.")
        timeframe = "5m"
    allow_down = env.get("PMUS_ALLOW_DOWN", "true").strip().lower() not in ("0", "false", "no", "off")
    price_streams = env.get("PMUS_PRICE_STREAMS", "on").strip().lower() not in ("0", "false", "no", "off")
    terry_need_move = env.get("PMUS_TERRY_NEED_MOVE", "on").strip().lower() not in ("0", "false", "no", "off")
    terry_late_only = env.get("PMUS_TERRY_LATE_ONLY", "off").strip().lower() in ("1", "true", "yes", "on")
    entry = env.get("PMUS_ENTRY", "taker").strip().lower()
    if entry not in ENTRIES:
        errors.append(f"PMUS_ENTRY must be taker or hybrid (got {entry!r}); using taker.")
        entry = "taker"
    strategy_name = env.get("PMUS_STRATEGY", "copy_terry").strip().lower()
    if strategy_name not in STRATEGIES:
        errors.append(f"PMUS_STRATEGY must be copy_terry, copy_paper or own (got {strategy_name!r}); "
                      "using copy_terry.")
        strategy_name = "copy_terry"
    fallback = env.get("PMUS_COPY_FALLBACK", "skip").strip().lower()
    if fallback not in COPY_FALLBACKS:
        errors.append(f"PMUS_COPY_FALLBACK must be skip or own (got {fallback!r}); using skip.")
        fallback = "skip"
    paper_url = env.get("PMUS_PAPER_URL", "http://127.0.0.1:7860/api/simple").strip()
    if not paper_url.startswith(("http://127.0.0.1:", "http://localhost:")):
        errors.append("PMUS_PAPER_URL must be on this PC (127.0.0.1 or localhost); using the default.")
        paper_url = "http://127.0.0.1:7860/api/simple"
    if values["price_min"] >= values["price_max"]:
        errors.append("PMUS_PRICE_MIN must be below PMUS_PRICE_MAX; using 0.50 to 0.95.")
        values["price_min"], values["price_max"] = 0.50, 0.95
    if values["edge_min"] >= values["edge_max"]:
        errors.append("PMUS_EDGE_MIN must be below PMUS_EDGE_MAX; using 0.04 to 0.50.")
        values["edge_min"], values["edge_max"] = 0.04, 0.50
    key_id = secret = ""
    if mode == "live":
        secrets = read_env_file(home / "secrets.env")
        key_id = secrets.get("PMUS_KEY_ID", "").strip()
        secret = secrets.get("PMUS_SECRET_KEY", "").strip()
    return (
        Settings(mode=mode, timeframe=timeframe, allow_down=allow_down, price_streams=price_streams,
                 entry=entry, strategy=strategy_name, terry_need_move=terry_need_move,
                 terry_late_only=terry_late_only,
                 copy_fallback=fallback, paper_url=paper_url,
                 key_id=key_id, secret_key=secret, home=home, **values),
        errors,
    )


DEFAULT_CONFIG = """# Polymarket US bot settings. Lines starting with # are notes.
# The bot reads this file when it starts; restart it after a change.

# dry_run = read real prices and log the trades it WOULD make (no orders).
# live    = real orders with real money. Also needs your API keys in
#           secrets.env AND the "Arm real money" step. Start with dry_run.
PMUS_MODE=dry_run

# 5m or 15m Bitcoin up/down markets.
PMUS_TIMEFRAME=5m

# Contracts per trade (each pays $1 if right). Hard maximum 50.
PMUS_SHARES=5
# Never spend more than this on one trade (before the fee). Hard maximum $50.
PMUS_MAX_TRADE_USD=5
# Stop for the rest of the day (UTC) after losing this much. Hard maximum $200.
PMUS_DAILY_LOSS_LIMIT_USD=15
PMUS_MAX_TRADES_PER_DAY=60
PMUS_MAX_CONSECUTIVE_LOSSES=6

# Trade only when the bot's chance beats the price by this much AFTER the fee.
PMUS_EDGE_MIN=0.04
PMUS_EDGE_MAX=0.50
# Prices move fast: the order may pay up to this much above the quoted price,
# but never more than leaves the edge above PMUS_EDGE_MIN.
PMUS_SLIPPAGE=0.02
PMUS_PRICE_MIN=0.50
PMUS_PRICE_MAX=0.95
PMUS_MIN_SECONDS_LEFT=60
PMUS_ALLOW_DOWN=true

# copy_paper = buy only what the practice bot (port 7860) bought this window,
# when Polymarket US's price still leaves the edge above with its chance.
# own = the bot's own model. With copy_paper and no pick to copy: skip or own.
# copy_terry = buy terrycalls.com's first call for each 5-minute window at the
# ask, 50-95c (owner's choice, 2026-12-10; no edge check: Terry publishes no
# chance with its live call).
PMUS_STRATEGY=copy_terry
PMUS_COPY_FALLBACK=skip
# on = with copy_terry, buy only if Bitcoin moved Terry's way in the 30 s
# before his call was seen (idea 22, owner's choice 2026-12-12). off = copy
# every call.
PMUS_TERRY_NEED_MOVE=on
# on = with copy_terry, buy only when Terry's first call was seen with 2
# minutes or less left in the window (idea 14). off = any time.
PMUS_TERRY_LATE_ONLY=off
# With late calls only: seconds between reads of Terry's site while a late call
# can still come (125 to 55 s left). 0.1 to 10.
PMUS_TERRY_POLL_SECONDS=1

# taker  = buy at the asking price (pays the taker fee).
# hybrid = early in the window, rest a buy at the bid (no fee); with
#          PMUS_MAKER_TAKE_SECONDS left, cancel it and buy at the ask only if
#          the edge after the fee still clears. Its simulated results are on
#          the status page either way ("Resting orders, simulated").
PMUS_ENTRY=taker
PMUS_MAKER_TAKE_SECONDS=90
PMUS_MAKER_EDGE_MIN=0.04

# on = Bitcoin prices streamed live from Coinbase and Kraken (and read from
# Bitstamp and Gemini every second) in the background; off = read all four
# every cycle, as before 2026-12-09.
PMUS_PRICE_STREAMS=on

# Polymarket US taker fee: rate x contracts x price x (1 - price).
PMUS_FEE_RATE=0.0695

# Live only: always leave at least this much in your account.
PMUS_MIN_CASH_RESERVE_USD=5
# Live only: stop trading (until you resume) once the account is worth this
# much or less: cash plus what's in open trades at cost. 0 turns it off.
PMUS_STOP_BELOW_USD=15

# Practice balance the dry run counts from.
PMUS_PAPER_START_USD=500
"""

SECRETS_TEMPLATE = """# Your Polymarket US API keys, from https://polymarket.us/developer
# Only needed for real-money (live) mode. Keep this file private:
# anyone with these can trade your account. Never paste them into a chat.
PMUS_KEY_ID=
PMUS_SECRET_KEY=
"""


def ensure_files(home: Path | None = None) -> Path:
    """Create the app folder, data folder and default config files if missing."""
    home = home or app_home()
    (home / "data").mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)
    cfg = home / "config.env"
    if not cfg.exists():
        cfg.write_text(DEFAULT_CONFIG, encoding="utf-8")
    sec = home / "secrets.env"
    if not sec.exists():
        sec.write_text(SECRETS_TEMPLATE, encoding="utf-8")
    return home
