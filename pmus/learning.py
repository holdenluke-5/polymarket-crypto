"""Learned chances: the bot's own chance blended with the market's price.

The paper trader's best strategy per trade ("Learning, 4¢ edge, 1 trade a
window") nudges its model toward the market:

    learned = sigmoid(a * logit(model) + b * logit(market mid))

with (a, b) fitted on finished windows. This is the same idea, fitted only on
THIS bot's own Polymarket US data (these markets settle on CF Benchmarks BRTI,
not the Chainlink price the paper bot sees, so its weights can't be copied).

- Samples: logged decisions with at least 60 s left, a model chance and a
  Yes bid/ask, in windows with a recorded result, since fresh prices began
  (state ``fresh_quotes_since``). Each window counts once, however many
  samples it has.
- It needs ``MIN_WINDOWS`` finished windows. The newest 20% are held out:
  the weights are fitted on the rest, and the learned chances are used only
  if they score better (Brier) than the raw model on the held-out windows.
  Then the weights are refitted on everything.
- Refit every hour. Until a fit passes, the bot trades on its raw model, as
  before. Pure standard library.
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any

MIN_WINDOWS = 100
HOLDOUT_FRACTION = 0.2
MIN_REMAINING_SECONDS = 60.0
REFIT_EVERY_SECONDS = 3600.0
WEIGHT_MIN, WEIGHT_MAX = 0.0, 1.5
STATE_KEY = "learning_fit"
_EPS = 1e-4


@dataclass(frozen=True)
class Sample:
    window: str
    model: float
    market: float
    up: float


@dataclass(frozen=True)
class Fit:
    a_model: float
    b_market: float
    active: bool
    reason: str
    fitted_at: float
    windows: int
    holdout_windows: int = 0
    brier_model: float | None = None
    brier_market: float | None = None
    brier_learned: float | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: Any) -> Fit | None:
        if not raw:
            return None
        try:
            data = json.loads(raw) if isinstance(raw, str) else dict(raw)
            return cls(**data)
        except (TypeError, ValueError):
            return None


def _clip(p: float) -> float:
    return min(1.0 - _EPS, max(_EPS, p))


def _logit(p: float) -> float:
    p = _clip(p)
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def market_mid(yes_bid: float | None, yes_ask: float | None) -> float | None:
    """The market's Up chance: the middle of the Yes bid and ask."""
    if yes_bid is None or yes_ask is None:
        return None
    if not (0.0 < yes_bid < 1.0 and 0.0 < yes_ask < 1.0) or yes_bid > yes_ask:
        return None
    return _clip((yes_bid + yes_ask) / 2.0)


def blend(model_up: float, market_up: float, a: float, b: float) -> float:
    p = _sigmoid(a * _logit(model_up) + b * _logit(market_up))
    return min(0.995, max(0.005, p))


def fit_weights(samples: list[Sample], ridge: float = 1e-3) -> tuple[float, float] | None:
    """Window-weighted logistic fit of (a, b) by Newton's method; None if it fails."""
    if not samples:
        return None
    per_window: dict[str, int] = defaultdict(int)
    for s in samples:
        per_window[s.window] += 1
    rows = [(_logit(s.model), _logit(s.market), s.up, 1.0 / per_window[s.window]) for s in samples]
    a, b = 0.5, 0.5
    for _ in range(60):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x0, x1, y, w in rows:
            p = _sigmoid(a * x0 + b * x1)
            r = w * (p - y)
            v = w * p * (1.0 - p)
            g0 += r * x0
            g1 += r * x1
            h00 += v * x0 * x0
            h01 += v * x0 * x1
            h11 += v * x1 * x1
        h00 += ridge
        h11 += ridge
        det = h00 * h11 - h01 * h01
        if not math.isfinite(det) or abs(det) < 1e-12:
            return None
        da = (h11 * g0 - h01 * g1) / det
        db = (h00 * g1 - h01 * g0) / det
        a, b = a - da, b - db
        if not (math.isfinite(a) and math.isfinite(b)):
            return None
        if max(abs(da), abs(db)) < 1e-9:
            break
    return min(WEIGHT_MAX, max(WEIGHT_MIN, a)), min(WEIGHT_MAX, max(WEIGHT_MIN, b))


def brier_scores(samples: list[Sample], a: float, b: float) -> tuple[float, float, float]:
    """Window-weighted Brier for (model, market, learned); lower is better."""
    per_window: dict[str, int] = defaultdict(int)
    for s in samples:
        per_window[s.window] += 1
    tm = tq = tl = den = 0.0
    for s in samples:
        w = 1.0 / per_window[s.window]
        tm += w * (s.model - s.up) ** 2
        tq += w * (s.market - s.up) ** 2
        tl += w * (blend(s.model, s.market, a, b) - s.up) ** 2
        den += w
    return tm / den, tq / den, tl / den


def compute_fit(samples: list[Sample], order: dict[str, float], now: float | None = None) -> Fit:
    """Fit on ``samples``; ``order`` maps each window to its start time."""
    now = time.time() if now is None else now
    windows = sorted({s.window for s in samples}, key=lambda w: order.get(w, 0.0))
    n = len(windows)
    if n < MIN_WINDOWS:
        return Fit(1.0, 0.0, False, f"needs {MIN_WINDOWS} finished windows (has {n})", now, n)
    held = set(windows[int(n * (1.0 - HOLDOUT_FRACTION)):])
    train = [s for s in samples if s.window not in held]
    test = [s for s in samples if s.window in held]
    weights = fit_weights(train)
    if weights is None:
        return Fit(1.0, 0.0, False, "the fit did not converge", now, n, len(held))
    bm, bq, bl = brier_scores(test, *weights)
    scores = dict(brier_model=round(bm, 5), brier_market=round(bq, 5), brier_learned=round(bl, 5))
    if not bl < bm:
        return Fit(*weights, False, "learned chances were not more accurate than the bot's own on "
                   "the newest windows", now, n, len(held), **scores)
    final = fit_weights(samples) or weights
    return Fit(*final, True, "learned chances beat the bot's own on the newest windows",
               now, n, len(held), **scores)


def samples_from_rows(rows: list[Any]) -> tuple[list[Sample], dict[str, float]]:
    """Rows of (window_slug, start_ts, up_chance, yes_bid, yes_ask, outcome)."""
    out: list[Sample] = []
    order: dict[str, float] = {}
    for r in rows:
        mid = market_mid(r["yes_bid"], r["yes_ask"])
        if mid is None or r["up_chance"] is None or r["outcome"] not in ("Up", "Down"):
            continue
        out.append(Sample(str(r["window_slug"]), _clip(float(r["up_chance"])), mid,
                          1.0 if r["outcome"] == "Up" else 0.0))
        order[str(r["window_slug"])] = float(r["start_ts"] or 0.0)
    return out, order


def adjust(fit: Fit | None, model_up: float, yes_bid: float | None, yes_ask: float | None) -> float | None:
    """The learned Up chance, or None when no active fit (trade on the raw model)."""
    if fit is None or not fit.active:
        return None
    mid = market_mid(yes_bid, yes_ask)
    if mid is None:
        return None
    return blend(model_up, mid, fit.a_model, fit.b_market)
