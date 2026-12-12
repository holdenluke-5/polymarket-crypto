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

from pmus import bands, clock, sims, stopsim, terry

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
.tabs { display:flex; gap:6px; margin:6px 0 4px; } .tabs button.on { border-color:var(--ink); font-weight:600; }
.chip { display:inline-block; padding:1px 7px; border-radius:10px; font-size:12px; border:1px solid var(--line); white-space:nowrap; }
.chip.good { border-color:var(--up); color:var(--up); } .chip.bad { border-color:var(--down); color:var(--down); }
td.name { min-width:220px; }
</style></head><body><main>
<h1>Polymarket US bot <span class="muted">beta</span></h1>
<div class="muted">Bitcoin up/down, __TIMEFRAME__ windows. Separate from the paper trader.</div>
<div id="banner" class="banner">Loading…</div>
<div class="tabs"><button id="tb-main" class="on" onclick="tab('main')">Overview</button><button id="tb-sims" onclick="tab('sims')">Simulations</button></div>
<section id="tab-main">
<div class="grid" id="tiles"></div>
<h2>Right now</h2><div class="tile" id="now">…</div>
<h2>Are the bot's chances right?</h2><div class="tile" id="calib">…</div>
<h2>Ready to trade bigger?</h2><div class="tile" id="ready">…</div>
<h2>Resting orders vs buying at the ask</h2><div class="tile" id="hybrid">…</div>
<h2>Fees and fills</h2><div class="tile" id="fees">…</div>
<h2>Simulated rules: one price range, and the bot's own chances</h2><div class="tile" id="bands">…</div>
<h2>Selling at a 50% loss? (simulated)</h2><div class="tile" id="stopsim">…</div>
<h2>TerryCalls (outside site, monitored)</h2><div class="tile" id="terry">…</div>
<h2>Trades</h2>
<table><thead><tr><th>Opened</th><th>Mode</th><th>Side</th><th class="num">Contracts</th><th class="num">Price</th><th class="num">Fee</th><th>Status</th><th class="num">Profit</th></tr></thead><tbody id="trades"></tbody></table>
<h2>Activity</h2><table><tbody id="events"></tbody></table>
<h2>Limits</h2><div class="tile muted" id="limits"></div>
</section>
<section id="tab-sims" hidden>
<h2>Every strategy being tested</h2>
<p class="muted">Real trades and simulations side by side, best profit first. Simulated buys assume the quoted price (waiting orders fill as soon as the price touches them), so real results would be somewhat worse. "Beating luck" needs 90+ settled trades, a profit, and z of 2 or more. Ideas are numbered as in the chat where they were proposed.</p>
<table><thead><tr><th>#</th><th>Strategy</th><th>Kind</th><th class="num">Settled</th><th class="num">Waiting</th><th class="num">Won</th><th class="num">Needed</th><th class="num">Profit</th><th class="num">Per trade</th><th class="num">z</th><th>Status</th></tr></thead><tbody id="simrows"><tr><td colspan="11" class="muted">Loading…</td></tr></tbody></table>
<p class="muted" id="simnote"></p>
</section>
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
function tab(name) {
  for (const n of ["main", "sims"]) {
    document.getElementById("tab-" + n).hidden = n !== name;
    document.getElementById("tb-" + n).className = n === name ? "on" : "";
  }
  try { localStorage.setItem("pmus-tab", name); } catch (e) {}
}
function renderSims(rows) {
  rows = (rows || []).slice().sort((a, b) => (b.pnl_usd ?? -1e9) - (a.pnl_usd ?? -1e9));
  document.getElementById("simrows").innerHTML = rows.map(r => {
    const cls = r.verdict === "beating luck" ? "good" : (r.verdict === "losing" ? "bad" : "");
    const pt = r.per_trade == null ? "—" : (r.per_trade >= 0 ? "+" : "") + (r.per_trade * 100).toFixed(1) + "¢";
    return `<tr><td>${esc(r.idea)}</td><td class="name">${esc(r.name)}` + (r.note ? `<div class="muted">${esc(r.note)}</div>` : "") +
      `</td><td class="muted">${esc(r.kind)}</td><td class="num">${r.n ?? 0}</td><td class="num">${r.open || ""}</td>` +
      `<td class="num">${pct(r.won)}</td><td class="num">${pct(r.break_even)}</td>` +
      `<td class="num ${(r.pnl_usd ?? 0) < 0 ? "neg" : "pos"}">${signed(r.pnl_usd)}</td><td class="num">${pt}</td>` +
      `<td class="num">${r.z == null || (r.n ?? 0) < 10 ? "—" : r.z.toFixed(1)}</td><td><span class="chip ${cls}">${esc(r.verdict)}</span></td></tr>`;
  }).join("") || `<tr><td colspan="11" class="muted">No simulations yet.</td></tr>`;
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
  renderSims(d.sims);
  document.getElementById("now").innerHTML =
    `<div><b>${esc(s.window || "")}</b> · ${s.seconds_left != null ? Math.round(s.seconds_left) + "s left" : ""}</div>` +
    `<div>Bitcoin ${usd(s.spot)} vs price to beat ${usd(s.price_to_beat)} · chance of Up ${pct(s.up_chance)}</div>` +
    `<div>Up costs ${c(s.up_ask)} · Down costs ${c(s.down_ask)}` + (s.edge != null ? ` · best edge after fee ${c(s.edge)} (${esc(s.side)})` : "") + `</div>` +
    `<div class="why">${s.action === "buy" ? "Bought: " : (s.action === "post" ? "Resting a buy: " : (s.action === "resting" ? "Resting: " : "Not trading: "))}${esc(s.reason || "")}</div>` +
    (d.spot_status ? `<div class="muted">Bitcoin prices: ${Object.entries(d.spot_status.how || {}).map(([k, v]) => esc(k) + " " + (v === "stream" ? "live" : "every second") + " (" + ((d.spot_status.ages || {})[k] ?? "?") + "s)").join(", ") || "none yet"}` +
      (Object.entries(d.spot_status.streams || {}).filter(([k, v]) => v !== "connected").map(([k, v]) => " · " + esc(k) + " stream " + esc(v)).join("")) + `</div>` : "") +
    (s.shadow ? `<div class="muted">Resting-order comparison (simulated): ${esc(s.shadow)}</div>` : "");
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
  const R = d.readiness || {};
  document.getElementById("ready").innerHTML = `<div><b>${esc(R.verdict || "")}</b></div>` +
    (R.checks || []).map(x => `<div>${x.ok ? "✓" : "✗"} ${esc(x.text)}</div>`).join("") +
    `<div class="muted" style="margin-top:6px">Advice only: the size is whatever PMUS_SHARES says.</div>`;
  const H = d.hybrid || {}, SH = H.shadow || {}, AC = H.actual || {};
  const perC = v => v == null ? "—" : (v >= 0 ? "+" : "") + (v * 100).toFixed(1) + "¢";
  document.getElementById("hybrid").innerHTML =
    `<div>Real orders: <b>${H.entry === "hybrid" ? "hybrid (resting at the bid early, the ask late)" : "buy at the ask"}</b>` +
    (H.maker_off ? ` · <span class="neg">${esc(H.maker_off)}</span>` : "") + `</div>` +
    `<div style="margin-top:6px">Simulated resting orders since ${t(SH.since)}: ${SH.posted || 0} posted, ${SH.maker_fills || 0} filled at the bid (no fee)` +
    (SH.fill_rate != null ? ` (${pct(SH.fill_rate)} of finished)` : "") + `, ${SH.taker_fills || 0} bought at the ask instead. ` +
    `Settled ${SH.settled || 0}: ${signed(SH.pnl_usd)}, ${perC(SH.pnl_per_contract)} a contract.` +
    (SH.maker_won != null ? ` Bid fills won ${pct(SH.maker_won)} at ${c(SH.maker_price)} (chance when posted ${pct(SH.maker_chance_at_post)}).` : "") + `</div>` +
    `<div>The bot's ${H.actual_mode === "live" ? "real" : "dry-run"} trades since then: ${AC.settled || 0} settled, ${signed(AC.pnl_usd)}, ${perC(AC.pnl_per_contract)} a contract.</div>` +
    `<div class="muted" style="margin-top:6px">A simulated bid fills only when the ask trades below it. The practice bot's resting orders lost money this way (filled mostly when the price moved against them), so real orders buy at the ask unless PMUS_ENTRY=hybrid.</div>`;
  const F = d.fee_tiers || {}, DF = d.down_fills || {};
  let fh = `<div>Real taker fills charged the API fee rate (0.0695): <b>${F.api || 0}</b> · the app rate (0.11): <b>${F.app || 0}</b>` +
    (F.unclear ? ` · can't tell from the rounding: ${F.unclear}` : "") + (F.maker ? ` · resting fills (no fee): ${F.maker}` : "") + `.` +
    (F.app && !F.api ? ` <span class="neg">Ask Polymarket US support why API orders get the app rate.</span>` : "") + `</div>` +
    `<div>${DF.count ? `Down fills: ${DF.count} (first ${t(DF.first_ts)} at ${c(DF.first_price)}).` : "No real Down order has filled yet."}</div>`;
  const PB = d.price_bands || [];
  if (PB.length) fh += `<table style="margin-top:8px"><thead><tr><th>Price paid (${d.price_bands_mode === "live" ? "real" : "dry run"})</th><th class="num">Trades</th><th class="num">Won</th><th class="num">Needed to break even</th><th class="num">Profit</th></tr></thead><tbody>` +
    PB.map(b => `<tr><td>${Math.round(b.low*100)}–${Math.round(b.high*100)}¢</td><td class="num">${b.n}</td><td class="num">${pct(b.won)}</td><td class="num">${pct(b.break_even)}</td><td class="num ${b.pnl_usd < 0 ? "neg" : "pos"}">${signed(b.pnl_usd)}</td></tr>`).join("") + `</tbody></table>`;
  document.getElementById("fees").innerHTML = fh;
  const zf = v => v == null ? "—" : v.toFixed(1);
  document.getElementById("bands").innerHTML = (d.bands || []).map(b => {
    const S = b.sim || {}, RL = b.real_since_update || {};
    return `<div style="margin-top:6px"><b>${esc(b.label || b.rule)}: ${esc(b.verdict)}</b></div>` +
      `<div>Simulated (same rules and chances, buys at the quoted ask with the fee): ${S.n || 0} settled` + (S.open ? ` (+${S.open} waiting)` : "") +
      `, won ${pct(S.won)} vs ${pct(S.break_even)} needed, ${signed(S.pnl_usd)} (z ${zf(S.z)}, needs 2 over 90+ trades).</div>` +
      (b.compare_real ? `<div>The bot's real trades at these prices since the update: ${RL.n || 0}, won ${pct(RL.won)}, ${signed(RL.pnl_usd)}.</div>` : "");
  }).join("") + `<div class="muted" style="margin-top:6px">Simulated buys assume the quoted price; real fills can be worse. Switching the real bot is PMUS_PRICE_MIN and PMUS_PRICE_MAX in config.env.</div>`;
  const SS = d.stop_sim || {};
  document.getElementById("stopsim").innerHTML =
    `<div>Real trades since ${t(SS.since)}: ${SS.trades || 0} settled. A ${Math.round((SS.fraction || 0.5) * 100)}% stop would have sold ${SS.stopped || 0}` +
    (SS.stopped ? ` (${SS.won_anyway} of them went on to win anyway)` : "") + `.</div>` +
    `<div>Profit without the stop ${signed(SS.pnl_real)} · with it ${signed(SS.pnl_with_stop)} · <b class="${(SS.difference || 0) < 0 ? "neg" : "pos"}">difference ${signed(SS.difference)}</b>.</div>` +
    `<div class="muted" style="margin-top:6px">Sells at the bid when it falls to half the price paid, paying the fee again. Nothing is actually sold; worth turning on only if it's ahead after 100+ trades.</div>`;
  const T = d.terry || {}, TR = T.record || {}, TV = T.vs_bot || {};
  let th = `<div>Monitoring terrycalls.com since ${t(T.since)}` + (T.error ? ` · <span class="neg">last read failed: ${esc(T.error)}</span>` : "") + `.</div>`;
  const D = T.desks || {};
  if (Object.keys(D).length) th += `<table style="margin-top:8px"><thead><tr><th>Desk</th><th class="num">Windows</th><th class="num">First call right</th><th class="num">It said</th><th class="num">Ask then</th><th class="num">Error score</th><th class="num">Locks right</th></tr></thead><tbody>` +
    Object.entries(D).map(([h, x]) => `<tr><td>${esc(h)}</td><td class="num">${x.windows}</td><td class="num">${pct(x.first_right)}</td><td class="num">${pct(x.first_p)}</td><td class="num">${c(x.first_ask)}</td><td class="num">${x.first_brier == null ? "—" : x.first_brier.toFixed(3)}</td><td class="num">${pct(x.lock_right)} (${x.lock_n})</td></tr>`).join("") + `</tbody></table>`;
  else th += `<div class="muted">No settled windows read yet (every 10 minutes).</div>`;
  if (TR.trades != null) th += `<div style="margin-top:6px">Terry's own trading (${esc(TR.version || "")}): ${TR.trades} trades, won ${pct(TR.win_rate)} (likely range ${pct(TR.low)}–${pct(TR.high)}) vs ${pct(TR.breakeven)} needed, ${signed(TR.pnl)}; worst trade ${signed(TR.worst)}.</div>`;
  if (TV.windows) th += `<div>This bot's real trades in windows Terry called: ${TV.windows}; agreed with its first call ${TV.agree} times. The bot won ${pct(TV.bot_won_when_agree)} when they agreed, ${pct(TV.bot_won_when_disagree)} when not.</div>`;
  const TS = d.terry_sim || {};
  th += `<div style="margin-top:8px"><b>Copying Terry's first 5-minute call (simulated): ${esc(TS.verdict || "")}</b></div>` +
    `<div>${TS.calls || 0} calls seen; ${TS.n || 0} settled` + (TS.open ? ` (+${TS.open} waiting)` : "") + (TS.outside_range ? `, ${TS.outside_range} outside 50–95¢ (not bought)` : "") +
    `: won ${pct(TS.won)} at ${c(TS.avg_price)} vs ${pct(TS.break_even)} needed, ${signed(TS.pnl_usd)} (z ${TS.z == null ? "—" : TS.z.toFixed(1)}).</div>` +
    `<div class="muted">Buys at this bot's own ask the moment it sees Terry's call, 2 contracts, fee included.</div>` +
    (TS.filters || []).map(F => `<div style="margin-top:4px"><b>…only when the bot's own chance beats the price by ${Math.round(F.edge*100)}¢+ after the fee: ${esc(F.verdict)}</b><br>` +
      `${F.n || 0} settled` + (F.open ? ` (+${F.open} waiting)` : "") + `: won ${pct(F.won)} at ${c(F.avg_price)} vs ${pct(F.break_even)} needed, ${signed(F.pnl_usd)} (z ${F.z == null ? "—" : F.z.toFixed(1)}).</div>`).join("");
  th += `<div class="muted" style="margin-top:6px">A call is only worth buying if it's right more often than its price: "It said" vs "Ask then". Read-only; nothing here trades.</div>`;
  document.getElementById("terry").innerHTML = th;
  const L = d.settings || {};
  document.getElementById("limits").innerHTML =
    `${L.shares} contracts a trade, at most ${usd(L.max_trade_usd)} each · stops for good (until you resume) if the account is worth ${usd(L.stop_below_usd)} or less · stop for the day after losing ${usd(L.daily_loss_limit_usd)} or ${L.max_consecutive_losses} losses in a row or ${L.max_trades_per_day} trades · ` +
    (L.strategy === "copy_terry" ? "copies terrycalls.com's first 5-minute call (no edge check) · " : L.strategy === "copy_paper" ? `copies the practice bot's picks (no pick: ${L.copy_fallback === "own" ? "uses its own model" : "no trade"}) · ` : "uses its own model · ") +
    `edge at least ${c(L.edge_min)} after a ${L.fee_rate} fee · prices ${c(L.price_min)}–${c(L.price_max)} · no new trades in the last ${L.min_seconds_left}s · one trade per window, held to the end · checks every ${L.poll_seconds}s` +
    (L.entry === "hybrid" ? ` · rests a buy at the bid (edge ${c(L.maker_edge_min)}, no fee) until ${L.maker_take_seconds}s are left, then buys the rest at the ask if the edge after the fee clears.` : ".");
}
try { if (localStorage.getItem("pmus-tab") === "sims") tab("sims"); } catch (e) {}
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


READY_TRADES = 300   # settled real trades before raising the size is worth considering
READY_Z = 2.0        # profit per trade this many standard errors above zero
APP_FEE_RATE = 0.11  # Polymarket US app tier 1 taker coefficient (docs.polymarket.us/fees)


def readiness(ledger, settings) -> dict[str, Any]:
    """Is there evidence enough to trade more than 2 contracts? (Advice only:
    nothing here changes the size; PMUS_SHARES does.)"""
    import math

    from pmus import fees

    rows = ledger.settled_trades("live")
    n = len(rows)
    pnl = [float(r["pnl_usd"] or 0.0) for r in rows]
    total = sum(pnl)
    mean = total / n if n else 0.0
    sd = math.sqrt(sum((x - mean) ** 2 for x in pnl) / (n - 1)) if n > 1 else 0.0
    z = (mean / (sd / math.sqrt(n))) if n > 1 and sd > 0 else None
    contracts = sum(float(r["qty_filled"] or 0.0) for r in rows)
    won = sum(1 for r in rows if r["outcome"] == r["side"])
    win_rate = won / n if n else None
    paid = sum(float(r["avg_price"] or 0.0) * float(r["qty_filled"] or 0.0) for r in rows)
    fee_paid = sum(float(r["fee_usd"] or 0.0) for r in rows)
    break_even = (paid + fee_paid) / contracts if contracts else None
    checks = [
        {"ok": n >= READY_TRADES, "text": f"{READY_TRADES}+ settled real trades (has {n})"},
        {"ok": n > 0 and total > 0, "text": f"profit after fees above zero ({'+' if total >= 0 else '-'}${abs(total):.2f})"},
        {"ok": z is not None and z >= READY_Z,
         "text": f"profit per trade clearly above zero, not luck (z {'—' if z is None else f'{z:.1f}'}, needs {READY_Z:.0f})"},
        {"ok": win_rate is not None and break_even is not None and win_rate > break_even,
         "text": ("win rate above the break-even rate "
                  + (f"({win_rate * 100:.1f}% vs {break_even * 100:.1f}%)" if win_rate is not None and break_even is not None
                     else "(no trades yet)"))},
    ]
    ok = all(c["ok"] for c in checks)
    return {"ready": ok, "checks": checks, "trades": n, "z": z, "pnl_usd": round(total, 2),
            "verdict": ("yes: the evidence supports a bigger size (still your call)" if ok
                        else f"not yet: keep {min(settings.shares, 2):g} contracts a trade")}


def fee_tiers(ledger, settings) -> dict[str, Any]:
    """Which fee rate each real taker fill was charged (from its fee and price)."""
    from pmus import fees

    tally = {"api": 0, "app": 0, "unclear": 0, "maker": 0}
    for r in ledger.filled_trades("live"):
        qty, price, fee = float(r["qty_filled"] or 0), float(r["avg_price"] or 0), float(r["fee_usd"] or 0)
        how = r.get("entry_how") or "taker"
        if how == "maker":
            tally["maker"] += 1
            continue
        if how != "taker" or qty <= 0 or not 0 < price < 1:
            tally["unclear"] += 1
            continue
        api = fees.taker_fee_usd(qty, price, settings.fee_rate)
        app = fees.taker_fee_usd(qty, price, APP_FEE_RATE)
        if api == app:
            tally["unclear"] += 1
        elif abs(fee - api) < 0.005:
            tally["api"] += 1
        elif abs(fee - app) < 0.005:
            tally["app"] += 1
        else:
            tally["unclear"] += 1
    return {**tally, "api_rate_seen": bool(ledger.get("api_fee_rate_seen"))}


def down_fills(ledger) -> dict[str, Any]:
    rows = [r for r in ledger.filled_trades("live") if r["side"] == "Down"]
    first = rows[0] if rows else None
    return {"count": len(rows), "first_ts": first["opened_ts"] if first else None,
            "first_price": first["avg_price"] if first else None}


def price_bands(ledger, mode: str) -> list[dict[str, Any]]:
    """Settled trades by the price paid: won vs the rate needed to break even."""
    bands = [(0.0, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.0)]
    out = []
    rows = ledger.settled_trades(mode)
    for lo, hi in bands:
        rs = [r for r in rows if lo <= float(r["avg_price"] or 0) < hi]
        contracts = sum(float(r["qty_filled"] or 0) for r in rs)
        if not rs or not contracts:
            continue
        paid = sum(float(r["avg_price"] or 0) * float(r["qty_filled"] or 0) for r in rs)
        fee = sum(float(r["fee_usd"] or 0) for r in rs)
        out.append({"low": lo, "high": hi, "n": len(rs),
                    "won": round(sum(1 for r in rs if r["outcome"] == r["side"]) / len(rs), 4),
                    "break_even": round((paid + fee) / contracts, 4),
                    "pnl_usd": round(sum(float(r["pnl_usd"] or 0) for r in rs), 2)})
    return out


def status_payload(bot, ledger, settings) -> dict[str, Any]:
    from time import time as _t

    day = clock.utc_day(_t())
    mode = bot.effective_mode()
    totals = ledger.totals(mode)
    shadow_since = float(ledger.get("hybrid_shadow_since") or 0.0)
    compare_mode = "live" if ledger.settled_trades("live") else "dry_run"
    spot_status = bot.spot.status() if hasattr(bot.spot, "status") else None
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
        "spot_status": spot_status,
        "calibration": ledger.calibration(since=float(ledger.get("fresh_quotes_since") or 0.0)),
        "learning": _learning_status(bot),
        "readiness": readiness(ledger, settings),
        "fee_tiers": fee_tiers(ledger, settings),
        "down_fills": down_fills(ledger),
        "price_bands": price_bands(ledger, compare_mode),
        "price_bands_mode": compare_mode,
        "bands": bands.summary(ledger, shadow_since),
        "stop_sim": stopsim.summary(ledger, float(ledger.get("stop_sim_since") or 0.0), settings.fee_rate),
        "terry": terry.summary(ledger, getattr(getattr(bot, "terry", None), "error", None)),
        "terry_sim": terry.sim_summary(ledger),
        "hybrid": {
            "entry": settings.entry,
            "maker_off": getattr(bot, "_maker_off", None),
            "shadow": ledger.shadow_summary(shadow_since),
            "actual": ledger.trade_summary(compare_mode, shadow_since),
            "actual_mode": compare_mode,
        },
    }
    try:
        out["sims"] = sims.table(ledger, settings, sims.existing_rows(
            ledger, settings, terry_sim=out["terry_sim"], bands_rows=out["bands"], stop=out["stop_sim"],
            shadow=out["hybrid"]["shadow"]))
    except Exception as exc:  # noqa: BLE001 - the page must still load
        out["sims"] = []
        out["sims_error"] = str(exc)[:200]
    if mode != "live":
        dry = ledger.totals("dry_run")
        out["paper_balance"] = round(settings.paper_start_usd + dry["pnl_usd"] - dry["open_cost_usd"], 2)
    return out
