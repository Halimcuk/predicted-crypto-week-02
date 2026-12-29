"""Kapuas Crypto Desk: live bot for predicted-crypto-week-02 (Python 3.13, stdlib only).

A seven-day predicted.gg crypto race scored by annualized MPPM(gamma=10) over
UTC calendar-day splits, paid places only above the cash par floor (score > 0).
Gamma 10 punishes large swings, so this bot aims for small, steady daily
returns rather than one big day: moderate exposure, hard stops, and gates
that stop it digging a hole it cannot climb out of before the deadline.

Strategy, in one paragraph: trend-following perpetuals on BTC, ETH and SOL
only (BTC-PERP.HYPERLIQUID, ETH-PERP.HYPERLIQUID, SOL-PERP.HYPERLIQUID;
spot coins are in class for this edition but are not traded here). Prices and
15-minute candles come from Hyperliquid's public info API, no key needed.
Each symbol gets a trend score from the gap between a 2-hour and an 8-hour
exponential average plus 4-hour momentum, scaled by realised volatility.
The target position per symbol is proportional to that score, capped at 65%
of equity per symbol and 180% of equity in total (effective leverage at
most 1.8x, under the 2x self-cap). Positions are only adjusted when the gap
to target exceeds 8% of equity, so fills come from genuine signal rotation
(at least 10 fills over the week) and never from churn.

Risk rules:
  * Every order is split into chunks of at most 20% of equity (the venue
    helper rejects single orders above 25% with size_cap) and tagged
    client_order_id mf1.<commit8>.<n> with a persisted sequence number.
  * Per-position stop: an adverse move of 1.8% from the tracked entry, or a
    position loss above 2.5% of equity, closes that symbol and cools it
    down for 6 hours. After a favourable move above 2.5%, a 1.2% retrace
    from the extreme also closes it, locking in part of the gain.
  * Daily loss gate: if equity falls 3% below the UTC day-split start, no
    new entries or increases for the rest of that UTC day (reductions and
    closes still allowed, so the bot is never locked in for the week). At
    5% down on the day, everything is flattened.
  * Kill switch: a 7% drawdown from the equity peak flattens the book,
    halts entries for 24 hours, and halves all caps afterwards.
  * Volatility filter: very high 15-minute volatility halves targets;
    extreme volatility blocks new entries.
  * Flatten: from 60 minutes before the deadline (2027-01-04T21:54:00Z,
    which is 5 January 2027 04:54 WIB) the book is flattened, aiming to be
    flat by 30 minutes before; no new entries in the last 3 hours.

The bot is idempotent and restart-safe: every cycle reconciles against the
venue's own account and positions, targets are computed from the actual
book, and cooldowns, entry prices, day-split equity, peak equity and the
order sequence live in a state file written atomically. A watchdog may kill
and restart it at any moment without double orders: a restarted cycle sees
the positions the previous one opened and only trades the remaining gap.

Modes and environment (never commit keys):
  BOT_MODE=dry        Default. No key needed, no real orders: simulated
                      equity of 100000 against live public prices.
  BOT_MODE=live       Requires CT_API_KEY (the bound agent's key) and
                      RACE_COMMIT8 (first 8 hex chars of the submitted
                      commit). Orders go to https://api.predicted.gg
                      (override with PREDICTED_API_URL or CT_API_URL).
  POLL_INTERVAL_SEC   Seconds between cycles (default 900, minimum 60).
  BOT_STATE           State file path (default bot_state.json beside bot.py).
  ONCE=1              Run one cycle and exit.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASES = ("BTC", "ETH", "SOL")
SYMBOLS = {base: f"{base}-PERP.HYPERLIQUID" for base in BASES}
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
USER_AGENT = "kapuas-crypto-desk/1.0"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_API_URL = "https://api.predicted.gg"

DEADLINE_TS = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc).timestamp()
NO_ENTRY_BEFORE_DEADLINE = 3 * 3600      # no new entries in the last 3 hours
FLATTEN_START_BEFORE_DEADLINE = 3600     # flatten from T-60min, flat by T-30min

MAX_SYMBOL_FRAC = 0.65       # target cap per symbol, fraction of equity
MAX_TOTAL_FRAC = 1.80        # total notional cap: effective leverage <= 1.8x
CHUNK_FRAC = 0.20            # one order is at most 20% of equity
REBALANCE_BAND = 0.08        # ignore target gaps below 8% of equity
ENTRY_SCORE = 0.35           # |score| needed to open or add
EXIT_SCORE = 0.10            # |score| below this closes an open position
STOP_ADVERSE = 0.018         # 1.8% adverse move from entry closes the symbol
STOP_EQUITY_FRAC = 0.025     # or a position loss above 2.5% of equity
TRAIL_ARM = 0.025            # trailing exit arms after +2.5% favourable
TRAIL_RETRACE = 0.012        # and fires on a 1.2% retrace from the extreme
STOP_COOLDOWN_SEC = 6 * 3600
DAY_GATE_LOSS = 0.03         # -3% on the UTC day: no new entries that day
DAY_FLATTEN_LOSS = 0.05      # -5% on the UTC day: flatten everything
KILL_DRAWDOWN = 0.07         # -7% from peak: flatten, halt 24h, halve caps
KILL_HALT_SEC = 24 * 3600
VOL_HALVE = 0.009            # 15m return stdev above this halves targets
VOL_BLOCK = 0.016            # above this, no new entries at all
MIN_ORDER_USD = 25.0
DUST_USD = 10.0              # residuals below this are left alone
DRY_EQUITY = 100000.0

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def http_json(url: str, payload: Any = None, api_key: str = "", timeout: int = 20) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(url, data=data, headers=headers,
                      method="GET" if payload is None else "POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


class State:
    """Persisted bot state, written atomically so a kill mid-write is safe."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
            except (OSError, ValueError) as exc:
                log(f"state file unreadable ({exc}); starting fresh, venue book still reconciles")
        # Sequence starts at the clock so a lost state file never reuses a
        # client_order_id the venue has already accepted.
        self.data.setdefault("seq", int(time.time()))
        self.data.setdefault("entries", {})       # base -> {price, qty, extreme}
        self.data.setdefault("cooldown_until", {})  # base -> epoch
        self.data.setdefault("day", "")           # UTC date of the day split
        self.data.setdefault("day_start_equity", 0.0)
        self.data.setdefault("peak_equity", 0.0)
        self.data.setdefault("halt_until", 0.0)
        self.data.setdefault("caps_halved", False)
        self.data.setdefault("fills", 0)
        self.data.setdefault("dry_cash", DRY_EQUITY)
        self.data.setdefault("dry_positions", {})  # base -> signed qty in coins
        self.data.setdefault("last_equity", 0.0)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def next_seq(self) -> int:
        self.data["seq"] = int(self.data["seq"]) + 1
        return int(self.data["seq"])


def fetch_candles(base: str, hours: int = 14) -> list[float]:
    """15-minute closes for one coin from Hyperliquid's public info API."""
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - hours * 3600 * 1000
    doc = http_json(HL_INFO_URL, {
        "type": "candleSnapshot",
        "req": {"coin": base, "interval": "15m", "startTime": start_ms, "endTime": end_ms},
    })
    closes = []
    if isinstance(doc, list):
        for candle in doc:
            try:
                close = float(candle["c"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(close) and close > 0:
                closes.append(close)
    return closes


def ema(values: list[float], span: int) -> float:
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def trend_score(closes: list[float]) -> tuple[float, float] | None:
    """Return (score in -1..1, 15m volatility) or None without enough data.

    Score blends the 2h-vs-8h EMA gap (trend direction and strength) with
    4-hour momentum, each normalised by realised volatility so a quiet drift
    and a violent spike are not sized the same.
    """
    if len(closes) < 36:  # need 9 hours of 15-minute candles
        return None
    returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    recent = returns[-32:]
    mean = sum(recent) / len(recent)
    vol = math.sqrt(sum((r - mean) ** 2 for r in recent) / len(recent))
    vol = max(vol, 0.0008)  # floor: a dead-flat tape must not inflate the score
    gap = (ema(closes, 8) - ema(closes, 32)) / closes[-1]
    momentum = math.log(closes[-1] / closes[-17])  # 4 hours
    raw = 0.65 * (gap / (vol * 4.0)) + 0.35 * (momentum / (vol * 4.0))
    score = math.tanh(raw)
    return score, vol


class Desk:
    def __init__(self) -> None:
        self.mode = os.environ.get("BOT_MODE", "dry").strip().lower()
        if self.mode not in ("dry", "live"):
            raise RuntimeError("BOT_MODE must be dry or live")
        self.api_key = os.environ.get("CT_API_KEY", "").strip()
        self.api_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                        or os.environ.get("CT_API_URL", "").strip()
                        or DEFAULT_API_URL).rstrip("/")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if self.mode == "live":
            if not self.api_key:
                raise RuntimeError("BOT_MODE=live needs CT_API_KEY; refusing to guess")
            if not COMMIT8_RE.match(self.commit8):
                raise RuntimeError("BOT_MODE=live needs RACE_COMMIT8 as 8 hex chars of the submitted commit")
        state_path = Path(os.environ.get("BOT_STATE", "").strip()
                          or Path(__file__).resolve().parent / "bot_state.json")
        self.state = State(state_path)
        self.equity = 0.0

    # -- venue reads -----------------------------------------------------
    def account_equity(self, prices: dict[str, float]) -> float:
        if self.mode == "dry":
            cash = float(self.state.data["dry_cash"])
            marked = sum(float(qty) * prices.get(base, 0.0)
                         for base, qty in self.state.data["dry_positions"].items())
            return cash + marked
        doc = http_json(f"{self.api_url}/v1/account", api_key=self.api_key)
        equity = float(doc.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"account equity unavailable: {str(doc)[:200]}")
        return equity

    def positions(self) -> dict[str, float]:
        """Signed quantity in coins per base, from the venue (or the dry book)."""
        if self.mode == "dry":
            return {base: float(self.state.data["dry_positions"].get(base, 0.0))
                    for base in BASES}
        doc = http_json(f"{self.api_url}/v1/positions", api_key=self.api_key)
        out = {base: 0.0 for base in BASES}
        for item in doc.get("items", []) if isinstance(doc, dict) else []:
            symbol = str(item.get("symbol", ""))
            for base in BASES:
                if symbol == SYMBOLS[base]:
                    try:
                        out[base] = float(item.get("qty") or 0.0)
                    except (TypeError, ValueError):
                        out[base] = 0.0
        return out

    # -- orders ----------------------------------------------------------
    def send_order(self, base: str, side: str, notional: float, price: float, reason: str) -> float:
        """Send one tagged chunk; returns the notional actually sent (0 on refusal)."""
        seq = self.state.next_seq()
        commit8 = self.commit8 if COMMIT8_RE.match(self.commit8) else "dryrun00"
        client_order_id = f"mf1.{commit8}.{seq}"
        log(f"ORDER {reason}: {side} {SYMBOLS[base]} notional={notional:.2f} "
            f"asset_class={ASSET_CLASS} type=market id={client_order_id}")
        if self.mode == "dry":
            qty = notional / price if side == "buy" else -notional / price
            book = self.state.data["dry_positions"]
            book[base] = float(book.get(base, 0.0)) + qty
            self.state.data["dry_cash"] = float(self.state.data["dry_cash"]) - qty * price
            self.state.data["fills"] = int(self.state.data["fills"]) + 1
            log("  dry mode: simulated fill, no live order sent")
            return notional
        payload = {
            "client_order_id": client_order_id,
            "symbol": SYMBOLS[base],
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "notional": f"{notional:.2f}",
            "time_in_force": TIME_IN_FORCE,
        }
        try:
            accepted = http_json(f"{self.api_url}/v1/orders", payload, api_key=self.api_key)
        except (RuntimeError, URLError, OSError) as exc:
            log(f"  chunk refused ({exc}); continuing, next cycle reconciles")
            return 0.0
        order = accepted.get("order") if isinstance(accepted, dict) else None
        status = order.get("status", "accepted") if isinstance(order, dict) else "accepted"
        self.state.data["fills"] = int(self.state.data["fills"]) + 1
        log(f"  accepted status={status}")
        return notional

    def trade_to(self, base: str, delta_notional: float, price: float, reason: str) -> float:
        """Move one symbol by delta_notional (signed), chunked at 20% of equity."""
        if abs(delta_notional) < MIN_ORDER_USD or price <= 0:
            return 0.0
        if self.equity <= 0:
            log(f"REFUSED {reason}: no equity reference to chunk against")
            return 0.0
        side = "buy" if delta_notional > 0 else "sell"
        remaining = abs(delta_notional)
        cap = CHUNK_FRAC * self.equity
        sent = 0.0
        while remaining >= MIN_ORDER_USD:
            chunk = round(min(remaining, cap), 2)
            got = self.send_order(base, side, chunk, price, reason)
            if got <= 0:
                break  # a refusal stops this target; do not hammer the venue
            sent += got
            remaining -= chunk
        return sent if side == "buy" else -sent

    def flatten(self, positions: dict[str, float], prices: dict[str, float], reason: str) -> None:
        for base in BASES:
            qty = positions.get(base, 0.0)
            price = prices.get(base, 0.0)
            if price <= 0 or abs(qty * price) < DUST_USD:
                continue
            self.trade_to(base, -qty * price, price, reason)
            self.state.data["entries"].pop(base, None)

    # -- risk gates ------------------------------------------------------
    def gates(self, now: float) -> tuple[bool, bool]:
        """Update day-split / peak bookkeeping; return (entries_blocked, flatten_now)."""
        data = self.state.data
        today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        if data["day"] != today or float(data["day_start_equity"]) <= 0:
            data["day"] = today
            data["day_start_equity"] = self.equity
            log(f"UTC day split {today}: start equity {self.equity:.2f}")
        data["peak_equity"] = max(float(data["peak_equity"]), self.equity)
        data["last_equity"] = self.equity

        day_start = float(data["day_start_equity"])
        peak = float(data["peak_equity"])
        blocked = False
        flatten_now = False
        if peak > 0 and self.equity <= peak * (1.0 - KILL_DRAWDOWN):
            if now >= float(data["halt_until"]):
                log(f"KILL SWITCH: equity {self.equity:.2f} is {KILL_DRAWDOWN:.0%} below "
                    f"peak {peak:.2f}; flattening, halting 24h, caps halved after")
                data["halt_until"] = now + KILL_HALT_SEC
                data["caps_halved"] = True
                flatten_now = True
            blocked = True
        if now < float(data["halt_until"]):
            blocked = True
        if day_start > 0 and self.equity <= day_start * (1.0 - DAY_FLATTEN_LOSS):
            log(f"DAILY GATE: equity {self.equity:.2f} is {DAY_FLATTEN_LOSS:.0%} below day "
                f"start {day_start:.2f}; flattening")
            flatten_now = True
            blocked = True
        elif day_start > 0 and self.equity <= day_start * (1.0 - DAY_GATE_LOSS):
            log(f"DAILY GATE: equity {self.equity:.2f} is {DAY_GATE_LOSS:.0%} below day "
                f"start {day_start:.2f}; no new entries today, closes still allowed")
            blocked = True
        return blocked, flatten_now

    def stop_check(self, base: str, qty: float, price: float, now: float) -> bool:
        """True when the per-position stop or trailing exit closes this symbol."""
        entries = self.state.data["entries"]
        if qty == 0 or price <= 0:
            entries.pop(base, None)
            return False
        entry = entries.get(base)
        if not isinstance(entry, dict) or float(entry.get("price", 0)) <= 0:
            # Position opened before a state loss: adopt the current price as
            # the reference rather than trading blind.
            entries[base] = {"price": price, "extreme": price}
            return False
        entry_price = float(entry["price"])
        direction = 1.0 if qty > 0 else -1.0
        move = direction * (price / entry_price - 1.0)
        extreme = float(entry.get("extreme", entry_price))
        extreme = max(extreme, price) if qty > 0 else min(extreme, price)
        entry["extreme"] = extreme
        favourable_peak = direction * (extreme / entry_price - 1.0)
        retrace = direction * (extreme - price) / entry_price
        position_loss = -move * abs(qty) * entry_price
        reason = ""
        if move <= -STOP_ADVERSE:
            reason = f"stop: {move:.2%} adverse from entry {entry_price:.4f}"
        elif position_loss > STOP_EQUITY_FRAC * self.equity:
            reason = f"stop: position loss {position_loss:.2f} above {STOP_EQUITY_FRAC:.1%} of equity"
        elif favourable_peak >= TRAIL_ARM and retrace >= TRAIL_RETRACE:
            reason = f"trailing exit: peak {favourable_peak:.2%}, retraced {retrace:.2%}"
        if not reason:
            return False
        log(f"{base} {reason}; closing and cooling down 6h")
        self.trade_to(base, -qty * price, price, f"{base} {reason.split(':')[0]}")
        entries.pop(base, None)
        self.state.data["cooldown_until"][base] = now + STOP_COOLDOWN_SEC
        return True


    # -- one cycle -------------------------------------------------------
    def cycle(self) -> None:
        now = time.time()
        prices: dict[str, float] = {}
        scores: dict[str, tuple[float, float]] = {}
        for base in BASES:
            try:
                closes = fetch_candles(base)
            except (RuntimeError, URLError, OSError, ValueError) as exc:
                log(f"{base} price feed failed ({exc}); symbol skipped this cycle")
                continue
            if not closes:
                log(f"{base} price feed returned no candles; symbol skipped")
                continue
            prices[base] = closes[-1]
            scored = trend_score(closes)
            if scored is not None:
                scores[base] = scored
        if not prices:
            log("no prices at all this cycle; holding the book untouched")
            return

        self.equity = self.account_equity(prices)
        positions = self.positions()
        book = ", ".join(
            f"{base} {positions[base] * prices.get(base, 0.0):+.0f}" for base in BASES)
        log(f"equity {self.equity:.2f} mode={self.mode} book notional: {book} "
            f"fills so far {self.state.data['fills']}")

        # Deadline flatten wins over every other rule.
        if now >= DEADLINE_TS - FLATTEN_START_BEFORE_DEADLINE:
            if any(abs(positions[b] * prices.get(b, 0.0)) >= DUST_USD for b in BASES):
                log("deadline flatten window: closing the whole book")
                self.flatten(positions, prices, "deadline flatten")
            else:
                log("deadline flatten window: book already flat")
            self.state.save()
            return

        blocked, flatten_now = self.gates(now)
        if flatten_now:
            self.flatten(positions, prices, "risk gate flatten")
            self.state.save()
            return
        if now >= DEADLINE_TS - NO_ENTRY_BEFORE_DEADLINE:
            blocked = True
            log("last 3 hours before deadline: no new entries")

        # Stops first: a stopped symbol sits out the rest of this cycle.
        stopped = set()
        for base in BASES:
            if base in prices and self.stop_check(base, positions[base], prices[base], now):
                stopped.add(base)
                positions[base] = 0.0

        caps_scale = 0.5 if self.state.data["caps_halved"] else 1.0
        targets: dict[str, float] = {}
        for base in BASES:
            current = positions[base] * prices.get(base, 0.0)
            if base in stopped or base not in scores:
                targets[base] = 0.0 if base in stopped else current
                continue
            score, vol = scores[base]
            log(f"{base} price {prices[base]:.4f} score {score:+.2f} vol15m {vol:.3%} "
                f"current {current:+.0f}")
            if abs(score) < EXIT_SCORE:
                targets[base] = 0.0
                continue
            if abs(score) < ENTRY_SCORE and current == 0:
                targets[base] = 0.0
                continue
            strength = min(1.0, abs(score))
            target = math.copysign(strength * MAX_SYMBOL_FRAC * caps_scale, score) * self.equity
            if vol > VOL_BLOCK:
                # Extreme volatility: hold or reduce, never grow.
                target = math.copysign(min(abs(target), abs(current)), target) \
                    if current and math.copysign(1, current) == math.copysign(1, target) else 0.0
                log(f"{base} volatility extreme; no growth this cycle")
            elif vol > VOL_HALVE:
                target *= 0.5
            if now < float(self.state.data["cooldown_until"].get(base, 0.0)):
                target = 0.0
                log(f"{base} in stop cooldown; staying flat")
            targets[base] = target

        # Total exposure cap: scale every target down together so the book
        # never exceeds the leverage self-cap, whatever the signals say.
        total = sum(abs(t) for t in targets.values())
        cap_total = MAX_TOTAL_FRAC * caps_scale * self.equity
        if total > cap_total and total > 0:
            factor = cap_total / total
            targets = {base: t * factor for base, t in targets.items()}
            log(f"total target {total:.0f} above cap {cap_total:.0f}; scaled by {factor:.2f}")

        for base in BASES:
            if base not in prices:
                continue
            current = positions[base] * prices[base]
            delta = targets[base] - current
            if abs(delta) < REBALANCE_BAND * self.equity and abs(targets[base]) > 0:
                continue  # close enough; churn helps nobody under gamma 10
            if abs(delta) < MIN_ORDER_USD:
                continue
            growing = abs(targets[base]) > abs(current) or (
                current != 0 and math.copysign(1, targets[base]) != math.copysign(1, current))
            if blocked and growing:
                log(f"{base} entries blocked by risk gate; skipping growth to {targets[base]:+.0f}")
                continue
            sent = self.trade_to(base, delta, prices[base], f"{base} trend rebalance")
            if sent != 0:
                new_notional = current + sent
                entries = self.state.data["entries"]
                if abs(new_notional) < DUST_USD:
                    entries.pop(base, None)
                elif base not in entries or math.copysign(1, new_notional) != math.copysign(1, current or new_notional):
                    entries[base] = {"price": prices[base], "extreme": prices[base]}
        self.state.save()


def main() -> int:
    desk = Desk()
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "900")))
    once = os.environ.get("ONCE", "") == "1"
    log(f"Kapuas Crypto Desk starting mode={desk.mode} symbols="
        f"{','.join(SYMBOLS[b] for b in BASES)} poll={poll}s "
        f"deadline={datetime.fromtimestamp(DEADLINE_TS, timezone.utc).isoformat()}")
    if desk.mode == "dry":
        log("dry mode: simulated equity, no key needed, no live orders will be sent")
    while True:
        try:
            desk.cycle()
        except Exception as exc:  # one bad cycle must not kill the week
            log(f"cycle error: {exc}")
            try:
                desk.state.save()
            except OSError:
                pass
        if once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
