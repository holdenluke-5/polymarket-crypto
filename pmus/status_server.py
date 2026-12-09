"""Local status page at http://127.0.0.1:7870 (this PC only).

Read-only, except two buttons that only make things SAFER: Stop (the bot
exits after its current cycle) and Disarm real money. Arming and resuming
after a safety stop are deliberately not on the page: they're commands the
owner runs (``arm`` / ``resume``), so nothing that can click a web page can
put money at risk. The buttons need a per-run token embedded in the page.
"""

from __future__ import annotations

import html
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from pmus import clock

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Polymarket US bot (beta)</title>
<style>
:root { --bg:#f6f5f1; --ink:#1d1d1b; --ink2:#5d5c57; --line:#dcdad3; --up:#1f7a4d; --down:#b3261e; --warn:#8a5a00; --card:#fff; }
@media (prefers-color-scheme: dark) { :root { --bg:#151514; --ink:#ecebe6; --ink2:#a3a19a; --line:#34332f; --up:#58c08b; --down:#ef7a70; --warn:#e2b04a; --card:#1e1e1c; } }
* { box-sizing:border-box; }
body { margin:0; font:15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; background:var(--bg); color:var(--ink); }
main { max-width:980px; margin:0 auto; padding:24px 20px 60px; }
h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:15px; margin:28px 0 8px; color:var(--ink2); text-transform:uppercase; letter-spacing:.04em; }
.banner { padding:12px 14px; border-radius:8px; border:1px solid var(--line); background:var(--card); margin:14px 0; font-weight:600; }
.banner.live { border-color:var(--down); color:var(--down); } .banner.halt { border-color:var(--warn); color:var(--warn); }
.grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; }
.tile { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:10px 12px; }
.tile .k { color:var(--ink2); font-size:12px; } .tile .v { font-size:20px; font-variant-numeric:tabular-nums; margin-top:2px; }
.pos { color:var(--up); } .neg { color:var(--down); }
table { width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:8px; overflow:hidden; font-variant-numeric:tabular-nums; }
th, td { text-align:left; padding:7px 10px; border-bottom:1px solid var(--line); font-size:13px; } th { color:var(--ink2); font-weight:600; }
td.num, th.num { text-align:right; }
.why { color:var(--ink2); } .muted { color:var(--ink2); font-size:13px; }
button { font:inherit; padding:7px 12px; border-radius:6px; border:1px solid var(--line); background:var(--card); color:var(--ink); cursor:pointer; }
button.danger { border-color:var(--down); color:var(--down); }
</style></head><body><main>
<h1>Polymarket US bot <span class="muted">beta</span></h1>
<div class="muted">Bitcoin up/down, __TIMEFRAME__ windows. Separate from the paper trader.</div>
<div id="banner" class="banner">Loading…</div>
<div class="grid" id="tiles"></div>
<h2>Right now</h2><div class="tile" id="now">…</div>
<h2>Are the bot's chances right?</h2><div class="tile" id="calib">…</div>
<h2>Trades</h2>
<table><thead><tr><th>Opened</th><th>Mode</th><th>Side</th><th class="num">Contracts</th><th class="num">Price</th><th class="num">Fee</th><th>Status</th><th class="num">Profit</th></tr></thead><tbody id="trades"></tbody></table>
<h2>Activity</h2><table><tbody id="events"></tbody></table>
<h2>Limits</h2><div class="tile muted" id="limits"></div>
<h2>Controls</h2>
<p class="muted">Stop ends the bot after its current check. Disarm turns real-money trading off. Arming and resuming are done with the desktop shortcuts, never from this page.</p>
<button onclick="post('/api/stop')">Stop the bot</button> <button class="danger" onclick="post('/api/disarm')">Disarm real money</button>
<p class="muted" id="msg"></p>
</main><script>
const TOKEN = "__TOKEN__";
const usd = v => v == null ? "—" : (v < 0 ? "-$" : "$") + Math.abs(v).toFixed(2);
const signed = v => v == null ? "—" : (v >= 0 ? "+$" : "-$") + Math.abs(v).toFixed(2);
const c = p => p == null ? "—" : (p * 100).toFixed(1) + "¢";
const pct = p => p == null ? "—" : (p * 100).toFixed(1) + "%";
const t = ts => ts ? new Date(ts * 1000).toLocaleString() : "—";
const esc = s => String(s ?? "").replace(/[&<>"]/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[ch]));
function tile(k, v, cls) { return `<div class="tile"><div class="k">${k}</div><div class="v ${cls||""}">${v}</div></div>`; }
async function post(path) {
  const r = await fetch(path, {method:"POST", headers:{"X-Token": TOKEN}});
  document.getElementById("msg").textContent = (await r.json()).message || "";
  refresh();
}
async function refresh() {
  let d; try { d = await (await fetch("/api/status")).json(); } catch (e) {
    document.getElementById("banner").textContent = "The bot isn't responding. Start it with the desktop shortcut."; return; }
  const s = d.snapshot || {}, b = document.getElementById("banner");
  b.className = "banner" + (s.mode === "live" ? " live" : "") + (s.halted ? " halt" : "");
  b.textContent = (s.mode_text || "") + (s.halted ? " · Trading halted: " + s.halted : "") + (d.state === "stopped" ? " · Stopped" : "");
  const today = d.today || {}, tot = d.totals || {};
  let tiles = tile("Profit today (UTC day)", signed(today.pnl_usd), today.pnl_usd < 0 ? "neg" : "pos")
    + tile("Trades today", (today.opened ?? 0) + " (" + (today.wins ?? 0) + " won)")
    + tile("Profit since start", signed(tot.pnl_usd), tot.pnl_usd < 0 ? "neg" : "pos")
    + tile("Fees paid", usd(tot.fees_usd));
  if (d.balance) tiles = tile("Account balance", usd(d.balance.current_usd)) + tile("Buying power", usd(d.balance.buying_power_usd)) + tiles;
  else tiles = tile("Practice balance", usd(d.paper_balance)) + tiles;
  document.getElementById("tiles").innerHTML = tiles;
  document.getElementById("now").innerHTML =
    `<div><b>${esc(s.window || "")}</b> · ${s.seconds_left != null ? Math.round(s.seconds_left) + "s left" : ""}</div>` +
    `<div>Bitcoin ${usd(s.spot)} vs price to beat ${usd(s.price_to_beat)} · chance of Up ${pct(s.up_chance)}</div>` +
    `<div>Up costs ${c(s.up_ask)} · Down costs ${c(s.down_ask)}` + (s.edge != null ? ` · best edge after fee ${c(s.edge)} (${esc(s.side)})` : "") + `</div>` +
    `<div class="why">${s.action === "buy" ? "Bought: " : "Not trading: "}${esc(s.reason || "")}</div>`;
  document.getElementById("trades").innerHTML = (d.trades || []).map(r =>
    `<tr><td>${t(r.opened_ts)}</td><td>${r.mode === "live" ? "LIVE" : "dry run"}</td><td>${esc(r.side)}</td>` +
    `<td class="num">${r.qty_filled ?? 0}</td><td class="num">${c(r.avg_price ?? r.limit_price)}</td><td class="num">${usd(r.fee_usd)}</td>` +
    `<td>${esc(r.status)}${r.outcome ? " (" + esc(r.outcome) + ")" : ""}</td>` +
    `<td class="num ${r.pnl_usd < 0 ? "neg" : (r.pnl_usd > 0 ? "pos" : "")}">${r.pnl_usd == null ? "—" : signed(r.pnl_usd)}</td></tr>`).join("")
    || `<tr><td colspan="8" class="muted">No trades yet.</td></tr>`;
  document.getElementById("events").innerHTML = (d.events || []).map(e =>
    `<tr><td>${t(e.ts)}</td><td>${esc(e.message)}</td></tr>`).join("");
  const K = d.calibration || {};
  let ch = "";
  if (!K.checks) {
    ch = "Not enough settled windows yet. Each window the bot watches is scored once its result is published (counting from " + t(K.since) + ", when the bot started getting fresh prices).";
  } else {
    const better = K.brier_model < K.brier_market;
    ch = `<div>Since ${t(K.since)}: scored on ${K.checks} checks across ${K.windows} settled windows. Error score (lower is better): ` +
      `<b>bot ${K.brier_model.toFixed(4)}</b> vs <b>market ${K.brier_market.toFixed(4)}</b>. ` +
      (better ? `<span class="pos">The bot's chances have been more accurate than the market's prices so far.</span>`
              : `<span class="neg">The market's prices have been more accurate than the bot's chances so far, so its "edges" are likely noise.</span>`) + `</div>`;
    ch += `<table style="margin-top:8px"><thead><tr><th>When the bot said Up was</th><th class="num">Checks</th><th class="num">Bot said</th><th class="num">Market said</th><th class="num">Up actually won</th></tr></thead><tbody>` +
      (K.bands || []).filter(b => b.n).map(b => `<tr><td>${Math.round(b.low*100)}–${Math.round(b.high*100)}%</td><td class="num">${b.n}</td><td class="num">${pct(b.model)}</td><td class="num">${pct(b.market)}</td><td class="num">${pct(b.up_rate)}</td></tr>`).join("") +
      `</tbody></table>`;
  }
  if (K.trades) ch += `<div style="margin-top:8px">Settled trades: ${K.trades}. The bot gave them ${pct(K.trade_chance)} on average, paid ${c(K.trade_price)}, and won ${pct(K.trade_won)}.</div>`;
  const LN = d.learning || {};
  ch += `<div style="margin-top:8px">Learned chances: ` + (LN.active
    ? `<b class="pos">in use</b> (bot ${LN.a_model.toFixed(2)} × its own, market ${LN.b_market.toFixed(2)} × the market's; ${esc(LN.reason)}, ${LN.windows} windows).`
    : `not in use, trading on the bot's own chances (${esc(LN.reason || "not fitted yet")}).`) + `</div>`;
  document.getElementById("calib").innerHTML = ch;
  const L = d.settings || {};
  document.getElementById("limits").innerHTML =
    `${L.shares} contracts a trade, at most ${usd(L.max_trade_usd)} each · stop for the day after losing ${usd(L.daily_loss_limit_usd)} or ${L.max_consecutive_losses} losses in a row or ${L.max_trades_per_day} trades · ` +
    (L.strategy === "copy_paper" ? `copies the practice bot's picks (no pick: ${L.copy_fallback === "own" ? "uses its own model" : "no trade"}) · ` : "uses its own model · ") +
    `edge at least ${c(L.edge_min)} after a ${L.fee_rate} fee · prices ${c(L.price_min)}–${c(L.price_max)} · no new trades in the last ${L.min_seconds_left}s · one trade per window, held to the end.`;
}
refresh(); setInterval(refresh, 4000);
</script></body></html>
"""


def make_handler(status_fn: Callable[[], dict[str, Any]], actions: dict[str, Callable[[], str]],
                 token: str, timeframe: str):
    page = PAGE.replace("__TOKEN__", token).replace("__TIMEFRAME__", html.escape(timeframe))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # keep the console quiet
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: Any) -> None:
            self._send(code, json.dumps(obj, default=str).encode("utf-8"), "application/json")

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/index.html"):
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/status":
                self._json(200, status_fn())
            else:
                self._json(404, {"message": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            action = actions.get(self.path)
            if action is None:
                self._json(404, {"message": "not found"})
                return
            if not secrets.compare_digest(self.headers.get("X-Token", ""), token):
                self._json(403, {"message": "refused: reload the page and try again"})
                return
            self._json(200, {"message": action()})

    return Handler


def serve(status_fn: Callable[[], dict[str, Any]], actions: dict[str, Callable[[], str]],
          port: int, timeframe: str) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(status_fn, actions, token, timeframe))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="status-page", daemon=True).start()
    return server


def _learning_status(bot) -> dict[str, Any]:
    fit = getattr(bot, "fit", None)
    if fit is None:
        return {"active": False, "reason": "not fitted yet", "windows": 0}
    from dataclasses import asdict
    return asdict(fit)


def status_payload(bot, ledger, settings) -> dict[str, Any]:
    from time import time as _t

    day = clock.utc_day(_t())
    mode = bot.effective_mode()
    totals = ledger.totals(mode)
    out = {
        "state": bot.snapshot.get("state", "running"),
        "snapshot": bot.snapshot,
        "today": ledger.day_stats(day, mode),
        "totals": totals,
        "trades": ledger.recent_trades(30),
        "events": ledger.recent_events(15),
        "settings": settings.public_dict(),
        "balance": bot.balance if mode == "live" else None,
        "paper_balance": None,
        "spot_errors": dict(bot.spot.errors),
        "calibration": ledger.calibration(since=float(ledger.get("fresh_quotes_since") or 0.0)),
        "learning": _learning_status(bot),
    }
    if mode != "live":
        dry = ledger.totals("dry_run")
        out["paper_balance"] = round(settings.paper_start_usd + dry["pnl_usd"] - dry["open_cost_usd"], 2)
    return out
