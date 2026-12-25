#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Reserve-velocity paper bot for the make.fun pump.fun 6h replay.

Idea: on a bonding curve the real SOL reserve only grows when net
buying is real, so I rank coins by how fast that reserve has grown
since first sight, cross-checked with distinct-buyer count and the
buy share of flow. Entries are small fixed tickets, never more than
five open, exits are mechanical (take-profit, stop, trailing stop,
time stop), and the entry bar relaxes in steps if the 20-coin
round-trip guardrail is behind schedule. Deterministic: no clock,
no randomness, no network; identical input batches give identical
order replies.
"""
import json
import sys

SOL = 1_000_000_000
TICKET = 60_000_000          # 0.06 SOL per entry
FLOOR_TICKET = 25_000_000    # skip entries smaller than 0.025 SOL
MAX_OPEN = 5
MAX_ORDERS = 16
TP = 1.20                    # sell at +20% versus entry mark
SL = 0.915                   # sell at -8.5%
TRAIL_ON = 1.10              # trailing stop arms at +10%
TRAIL_BACK = 0.95            # ...and fires 5% below the peak
HOLD_LIMIT = 4200            # slots; flat-ish positions time out
GUARDRAIL_TARGET = 26        # aim above the 20-coin minimum


class Track:
    """Per-mint rolling state built from events and marks."""

    __slots__ = ("mint", "born_price", "price", "peak", "reserve",
                 "reserve0", "buyers", "buy_flow", "sell_flow",
                 "trades", "seen_slot", "done")

    def __init__(self, mint, price, reserve, slot):
        self.mint = mint
        self.born_price = price
        self.price = price
        self.peak = price
        self.reserve = reserve
        self.reserve0 = reserve
        self.buyers = set()
        self.buy_flow = 0
        self.sell_flow = 0
        self.trades = 0
        self.seen_slot = slot
        self.done = False

    def refresh(self, price, reserve, slot):
        if price > 0:
            self.price = price
            if price > self.peak:
                self.peak = price
        if reserve > 0:
            self.reserve = reserve
            if self.reserve0 <= 0:
                self.reserve0 = reserve
        self.seen_slot = slot

    def reserve_growth(self):
        if self.reserve0 <= 0:
            return 0.0
        return self.reserve / self.reserve0

    def buy_share(self):
        total = self.buy_flow + self.sell_flow
        return self.buy_flow / total if total > 0 else 0.0


def mark_price(msg_part):
    vsol = int(msg_part.get("virtual_sol_reserves")
               or msg_part.get("virtual_quote_reserves") or 0)
    vtok = int(msg_part.get("virtual_token_reserves") or 0)
    return vsol / vtok if vtok > 0 and vsol > 0 else 0.0


def real_reserve(msg_part):
    return int(msg_part.get("real_sol_reserves")
               or msg_part.get("real_quote_reserves") or 0)


class Bot:
    def __init__(self):
        self.tracks = {}
        self.entry_mark = {}
        self.entry_peak = {}
        self.entry_slot = {}
        self.waiting_buy = set()
        self.waiting_sell = set()
        self.ever_bought = set()
        self.first_slot = None
        self.seq_no = 0

    # -- state updates -------------------------------------------------
    def note_fills(self, fills, positions):
        for fill in fills or []:
            mint = fill.get("mint")
            if fill.get("status") != "filled":
                self.waiting_buy.discard(mint)
                self.waiting_sell.discard(mint)
                if fill.get("side") == "buy":
                    self.entry_mark.pop(mint, None)
                    self.entry_peak.pop(mint, None)
                    self.entry_slot.pop(mint, None)
                    self.ever_bought.discard(mint)
            elif fill.get("side") == "sell":
                self.waiting_sell.discard(mint)
        for mint in list(self.waiting_buy):
            if mint in positions:
                self.waiting_buy.discard(mint)

    def note_events(self, events, slot):
        for ev in events or []:
            mint = ev.get("mint")
            if not mint:
                continue
            kind = ev.get("event")
            if kind == "CompleteEvent":
                track = self.tracks.get(mint)
                if track is not None:
                    track.done = True
                continue
            if kind not in ("TradeEvent", "CreateEvent"):
                continue
            price = mark_price(ev)
            reserve = real_reserve(ev)
            track = self.tracks.get(mint)
            if track is None:
                if price <= 0:
                    continue
                track = Track(mint, price, reserve, slot)
                self.tracks[mint] = track
            track.refresh(price, reserve, slot)
            if kind == "TradeEvent":
                track.trades += 1
                amount = int(ev.get("sol_amount")
                             or ev.get("quote_amount") or 0)
                if ev.get("is_buy"):
                    track.buy_flow += amount
                    user = ev.get("user")
                    if user:
                        track.buyers.add(user)
                else:
                    track.sell_flow += amount

    def note_marks(self, marks, slot):
        for mark in marks or []:
            mint = mark.get("mint")
            if not mint:
                continue
            price = mark_price(mark)
            reserve = real_reserve(mark)
            track = self.tracks.get(mint)
            if track is None:
                if price > 0:
                    self.tracks[mint] = Track(mint, price, reserve, slot)
                continue
            track.refresh(price, reserve, slot)

    # -- decisions -----------------------------------------------------
    def exit_orders(self, positions, slot):
        orders = []
        for mint, amount in positions.items():
            if mint in self.waiting_sell or len(orders) >= MAX_ORDERS:
                continue
            track = self.tracks.get(mint)
            price = track.price if track else 0.0
            base = self.entry_mark.get(mint, 0.0)
            if price > 0 and price > self.entry_peak.get(mint, 0.0):
                self.entry_peak[mint] = price
            peak = self.entry_peak.get(mint, 0.0)
            held = slot - self.entry_slot.get(mint, slot)
            sell = bool(track and track.done)
            if base > 0 and price > 0:
                ratio = price / base
                if ratio >= TP or ratio <= SL:
                    sell = True
                elif peak >= base * TRAIL_ON and price <= peak * TRAIL_BACK:
                    sell = True
                elif held > HOLD_LIMIT and ratio < 1.04:
                    sell = True
            elif held > HOLD_LIMIT * 2:
                sell = True
            if sell:
                self.seq_no += 1
                orders.append({
                    "side": "sell",
                    "client_id": "x%d" % self.seq_no,
                    "mint": mint,
                    "token_amount": str(amount),
                    "max_slippage_bps": 900,
                })
                self.waiting_sell.add(mint)
        return orders

    def entry_bar(self, elapsed):
        """(min buyers, min reserve, min rise, max rise) by pacing."""
        bought = len(self.ever_bought)
        if elapsed > 42000 and bought < 20:
            return 4, 8 * SOL, 1.02, 2.80
        if elapsed > 24000 and bought < 13:
            return 7, 12 * SOL, 1.04, 2.40
        if elapsed > 12000 and bought < 7:
            return 9, 15 * SOL, 1.06, 2.20
        return 11, 17 * SOL, 1.07, 2.10

    def entry_orders(self, positions, cash, slot, elapsed, room):
        orders = []
        if room <= 0 or cash <= FLOOR_TICKET:
            return orders
        min_buyers, min_reserve, min_rise, max_rise = self.entry_bar(elapsed)
        ranked = []
        for track in self.tracks.values():
            if track.done or track.mint in positions:
                continue
            if track.mint in self.waiting_buy or track.mint in self.ever_bought:
                continue
            if slot - track.seen_slot > 700:
                continue
            if len(track.buyers) < min_buyers:
                continue
            if not (min_reserve <= track.reserve <= 78 * SOL):
                continue
            if track.born_price <= 0 or track.price <= 0:
                continue
            rise = track.price / track.born_price
            if rise < min_rise or rise > max_rise:
                continue
            if track.peak > 0 and track.price < track.peak * 0.93:
                continue
            if track.buy_share() < 0.68:
                continue
            score = (track.reserve_growth() * 6.0
                     + len(track.buyers) * 0.35
                     + track.buy_share() * 8.0
                     - abs(rise - 1.45) * 3.0
                     + min(track.trades, 80) * 0.04)
            ranked.append((score, track.mint, track))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        for _score, _mint, track in ranked:
            if room <= 0 or len(orders) >= MAX_ORDERS:
                break
            stake = min(TICKET, cash // 4, track.reserve // 100)
            if stake < FLOOR_TICKET:
                continue
            self.seq_no += 1
            orders.append({
                "side": "buy",
                "client_id": "e%d" % self.seq_no,
                "mint": track.mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": 700,
            })
            self.waiting_buy.add(track.mint)
            self.ever_bought.add(track.mint)
            self.entry_mark[track.mint] = track.price
            self.entry_peak[track.mint] = track.price
            self.entry_slot[track.mint] = slot
            cash -= stake
            room -= 1
        return orders

    def handle(self, msg):
        seq = msg.get("seq", 0)
        slot = int(msg.get("slot", 0))
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        account = msg.get("account") or {}
        cash = int(account.get("cash_lamports", 0))
        positions = {}
        for pos in account.get("positions") or []:
            amount = int(pos.get("token_amount", 0))
            if amount > 0:
                positions[pos["mint"]] = amount
        self.note_fills(msg.get("fills"), positions)
        self.note_events(msg.get("events"), slot)
        self.note_marks(msg.get("marks"), slot)
        orders = self.exit_orders(positions, slot)
        room = MAX_OPEN - len(positions) - len(self.waiting_buy)
        orders += self.entry_orders(positions, cash, slot, elapsed,
                                    min(room, MAX_ORDERS - len(orders)))
        return {"type": "reply", "seq": seq, "orders": orders[:MAX_ORDERS]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "done":
            break
        if kind != "batch":
            continue
        out.write(json.dumps(bot.handle(msg)) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
