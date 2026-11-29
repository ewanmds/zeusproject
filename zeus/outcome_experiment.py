"""Bounded read-only capture and deterministic Outcome experiment reports."""
import argparse
import atexit
from collections import defaultdict, deque
from dataclasses import dataclass
import gzip
import heapq
import json
import logging
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time

from zeus.outcome_adaptive import (
    adaptive_rank, confirm_rotation, expected_quote_value, flow_per_minute, project_candidate, rotation_gain,
)


WINDOW = 600
LOG_BYTES = 250 * 1024 * 1024
LOG_TTL = 72 * 3600
_journal = None
_journal_lock = threading.Lock()


class CaptureJournal:
    def __init__(self, folder):
        self.root = Path(folder)
        self.pending = queue.Queue(maxsize=4096)
        self.dropped = 0
        self.error = None
        self.enqueue_lock = threading.Lock()
        self.worker = threading.Thread(target=self._write, name="outcome-capture", daemon=True)
        self.worker.start()

    def submit(self, kind, market, data):
        with self.enqueue_lock:
            try:
                self.pending.put_nowait({"t": time.time_ns(), "kind": kind, "market": market, "data": data})
            except queue.Full:
                self.dropped += 1

    def close(self):
        if self.worker.is_alive():
            self.pending.put(None, timeout=2)
            self.worker.join(timeout=5)
        if self.error:
            raise RuntimeError("Outcome capture failed") from self.error

    def _prune(self, active):
        segments = {}
        for path in sorted(self.root.glob("outcome-*-*.jsonl*")):
            try:
                if path.is_file():
                    segments[path] = path.stat()
            except FileNotFoundError:
                continue
        total = sum(stat.st_size for stat in segments.values())
        for path, stat in segments.items():
            if (path.name.split("-")[1] < active.name.split("-")[1]
                    and (total > LOG_BYTES or time.time() - stat.st_mtime > LOG_TTL)):
                total -= stat.st_size
                path.unlink(missing_ok=True)

    def _write(self):
        stream = None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            current = None
            pending_count = 0
            reported_drops = 0
            last_flush = time.monotonic()
            while True:
                try:
                    record = self.pending.get(timeout=1)
                except queue.Empty:
                    if stream:
                        stream.flush()
                    continue
                if record is None:
                    break
                slot = int(record["t"] // (WINDOW * 10**9))
                if slot != current:
                    if stream:
                        stream.close()
                    path = self.root / f"outcome-{slot:010d}-{os.getpid()}.jsonl.gz"
                    stream = gzip.open(path, "at", compresslevel=3, encoding="utf-8")
                    current = slot
                    self._prune(path)
                if self.dropped != reported_drops:
                    gap = {**record, "kind": "gap", "data": {"dropped": self.dropped - reported_drops}}
                    stream.write(json.dumps(gap, separators=(",", ":")) + "\n")
                    reported_drops = self.dropped
                try:
                    stream.write(json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n")
                except (TypeError, ValueError):
                    self.dropped += 1
                pending_count += 1
                if pending_count >= 100 or time.monotonic() - last_flush >= 1:
                    stream.flush()
                    last_flush, pending_count = time.monotonic(), 0
        except OSError as exc:
            self.error = exc
            logging.getLogger(__name__).exception("Outcome capture unavailable")
        finally:
            if stream:
                stream.close()


def capture_event(kind, market, data):
    global _journal
    folder = os.getenv("ZEUS_OUTCOME_CAPTURE")
    if not folder:
        return
    if _journal is None:
        with _journal_lock:
            if _journal is None:
                _journal = CaptureJournal(folder)
                atexit.register(_journal.close)
    _journal.submit(kind, market, data)


def capture_book(market, book):
    try:
        levels = [[{"px": row["px"], "sz": row["sz"]} for row in side[:6]] for side in book["levels"]]
        capture_event("book", market, {"time": book["time"], "levels": levels})
    except (KeyError, TypeError):
        pass


def capture_trade(trade):
    capture_event("trade", trade["coin"], {key: trade[key] for key in ("tid", "side", "px", "sz", "time") if key in trade})


def events(folder):
    """Merge writers by receive timestamp. Read at most one 10-minute segment at a time."""
    slots = defaultdict(list)
    for path in Path(folder).glob("outcome-*-*.jsonl*"):
        slots[path.name.split("-")[1]].append(path)

    def records(path):
        opener = gzip.open if path.suffix == ".gz" else open
        last_stamp = int(path.name.split("-")[1]) * WINDOW * 10**9
        try:
            with opener(path, "rt", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    last_stamp = record["t"]
                    yield record
        except EOFError:
            yield {"t": last_stamp, "kind": "gap", "market": "", "data": {}}

    for slot in sorted(slots):
        yield from heapq.merge(*(records(path) for path in slots[slot]), key=lambda x: x["t"])


@dataclass
class PaperOrder:
    buy: bool
    price: float
    qty: float
    ahead: float
    oid: int
    placed_at: float

    def trade(self, trade):
        price = float(trade["px"])
        if (self.buy and (trade["side"] != "A" or price > self.price)
                or not self.buy and (trade["side"] != "B" or price < self.price)):
            return 0.0
        quantity = float(trade["sz"])
        ahead = min(quantity, self.ahead)
        self.ahead -= ahead
        fill = min(self.qty, quantity - ahead)
        self.qty -= fill
        return fill


class PaperStrategy:
    """One group with identical starting funds and conservative public queues."""
    def __init__(self, mode, cash, nominal, cap, fee_bps):
        self.mode, self.cash, self.nominal, self.cap = mode, cash, nominal, cap
        self.fee_rate = fee_bps / 10000
        self.market, self.position, self.basis = None, 0.0, 0.0
        self.orders = {}
        self.volume = self.fees = self.gross = 0.0
        self.leg_volume = self.last_fill = self.started = 0.0
        self.fills = self.serial = self.cancels = self.rotations = self.dust = 0
        self.filled_orders = set()
        self.draining = False
        self.last_drains = []
        self.cooldown = {}
        self.confirm = {}

    def on_trade(self, coin, trade, now):
        if coin != self.market:
            return
        for buy, order in list(self.orders.items()):
            if float(trade["time"]) / 1000 <= order.placed_at:
                continue
            qty = order.trade(trade)
            if not qty:
                continue
            value = qty * order.price
            if buy:
                self.cash -= value
                self.basis += value
                self.position += qty
            else:
                cost = qty * self.basis / self.position
                fee = value * self.fee_rate
                self.fees += fee
                self.gross += value - cost
                self.cash += value - fee
                self.basis -= cost
                self.position -= qty
            self.fills += 1
            self.filled_orders.add(order.oid)
            self.volume += value
            self.leg_volume += value
            self.last_fill = now
            if order.qty <= 1e-9:
                self.orders.pop(buy)

    def cancel(self, side):
        if self.orders.pop(side, None):
            self.cancels += 1

    def quote(self, side, price, qty, levels, trades, flow, now):
        resting = self.orders.get(side)
        if resting:
            if (resting.price >= price if side else resting.price <= price) or now - resting.placed_at < 2:
                return
            if self.mode != "legacy" and not self.draining:
                kept = expected_quote_value(levels, resting.price, resting.qty, 0, side, trades, now, flow)
                moved = expected_quote_value(levels, price, qty, 0, side, trades, now, flow)
                if moved is None or kept is None or moved <= kept or moved < kept * 1.20:
                    return
            self.cancel(side)
        if qty * price >= 10:
            self.serial += 1
            ahead = sum(size for px, size in levels if (px >= price if side else px <= price))
            self.orders[side] = PaperOrder(side, price, qty, ahead, self.serial, now)

    def step(self, now, candidates, market_data, history):
        available = [row for row in candidates if self.cooldown.get(row["market"], 0) <= now]
        if self.mode == "legacy":
            available.sort(key=lambda row: (-row["volume_usd_1m"], row["queue_proxy_sec"], row["market"]))
        else:
            available.sort(key=lambda row: adaptive_rank(row, {}, now))
        top = next((row for row in available if row["market"] != self.market), None)
        if self.market and not self.draining and top:
            age = now - self.started
            rank = next((i for i, row in enumerate(available) if row["market"] == self.market), math.inf)
            better = rank > 0 and (not self.last_fill or self.leg_volume * 60 / max(age, 1) < self.nominal)
            if self.mode != "legacy":
                current = market_data.get(self.market)
                gain = rotation_gain(top, current, self.leg_volume * 60 / max(age, 1), self.position, now)
                better = confirm_rotation(self.confirm, top["market"], bool(gain and gain[1]), now)
            if age >= (60 if not self.last_fill else 180) and now - self.last_fill >= 30 and better:
                self.draining = True
                self.drain_at = now
                self.cancel(True)
        current = market_data.get(self.market)
        if self.draining and current:
            remaining = self.orders.get(False)
            if (remaining and remaining.qty * remaining.price < 10 and self.position * current["ask"] < 10
                    and now - self.drain_at >= 90):
                self.cancel(False)
            if self.position * current["ask"] < 10 and not self.orders:
                if self.position > 0:
                    self.dust += 1
                self.last_drains.append(now - self.drain_at)
                self.cooldown[self.market] = now + (7 * 86400 if self.position else 300)
                self.market, self.position, self.basis, self.draining = None, 0.0, 0.0, False
                self.rotations += 1
        if self.market is None and top:
            self.market, self.started, self.leg_volume, self.last_fill = top["market"], now, 0.0, 0.0
            self.confirm.clear()
            current = market_data[self.market]
        if not current or not self.market:
            return
        bid, ask = current["bid"], current["ask"]
        if self.mode == "inside":
            bid_tick = 10 ** max(-8, math.floor(math.log10(bid)) - 4)
            ask_tick = 10 ** max(-8, math.floor(math.log10(ask)) - 4)
            if bid + bid_tick < ask - ask_tick:
                bid, ask = round(bid + bid_tick, 8), round(ask - ask_tick, 8)
        resting = self.orders.get(False)
        if self.position >= 1 and not (resting and resting.qty * resting.price < 10 and resting.price > bid):
            sell_size = self.position if self.draining or self.mode != "legacy" else min(self.position, math.floor(self.nominal / ask))
            self.quote(False, ask, sell_size, current["asks"], history[self.market], current["buy_flow_tokens_min"], now)
        if not self.draining and current["eligible"]:
            cap = max(0, min(self.cap - self.position * ask, self.cash))
            if self.mode != "legacy":
                projected = project_candidate(current, self.nominal, cap)
                qty = math.floor(min(cap, projected.get("projected_size_usd", 0)) / bid + 1e-9)
            else:
                qty = math.floor(min(cap, self.nominal) / bid)
            if qty * bid < 10:
                self.cancel(True)
            else:
                self.quote(True, bid, qty, current["bids"], history[self.market], current["sell_flow_into_bid_tokens_min"], now)

    def summary(self):
        drains = sorted(self.last_drains)
        return dict(volume_usd=self.volume, fills=self.fills, filled_orders=len(self.filled_orders), cancels=self.cancels,
                    fees=self.fees, gross=self.gross, cost_per_million=(self.fees - self.gross)*1e6/self.volume if self.volume else None,
                    dust=self.dust, rotations=self.rotations,
                    drain_p90=drains[math.ceil(.9 * len(drains)) - 1] if drains else None)


def replay(folder, nominal, funds, cap, fee_bps, side, spread_cap):
    from zeus.outcome_flow import before_event, flow_metrics
    arms = {name: PaperStrategy(name, funds, nominal, cap, fee_bps) for name in ("legacy", "adaptive", "inside")}
    catalog, books = {}, {}
    history = defaultdict(lambda: deque(maxlen=2000))
    last_step = 0
    trade_seen = defaultdict(dict)
    first = last = None
    gaps, windows = set(), defaultdict(int)
    for event in events(folder):
        now, kind, coin, payload = event["t"] / 1e9, event["kind"], event["market"], event["data"]
        if kind not in {"book", "trade", "catalog", "gap"}:
            continue
        if last is not None and now - last > 15:
            gaps.update(range(int(last // WINDOW), int(now // WINDOW) + 1))
            books.clear()
            history.clear()
            for arm in arms.values():
                arm.cancel(True)
                arm.cancel(False)
        first, last = (first if first is not None else now), now
        if kind == "gap":
            gaps.add(int(now // WINDOW))
            books.clear()
            history.clear()
            for arm in arms.values():
                arm.cancel(True)
                arm.cancel(False)
            continue
        if kind == "catalog":
            catalog = {row["id"]: row for row in payload}
            continue
        if not coin.startswith("#") or not coin.endswith("1" if side == "no" else "0"):
            continue
        if kind == "book":
            try:
                levels = [[(float(x["px"]), float(x["sz"])) for x in rows] for rows in payload["levels"]]
                if all(levels) and abs(now - float(payload["time"]) / 1000) <= 5:
                    books[coin] = (now, levels)
            except (KeyError, ValueError, TypeError):
                pass
        elif kind == "trade":
            try:
                stamp, px, sz = float(payload["time"]) / 1000, float(payload["px"]), float(payload["sz"])
                tid = payload["tid"]
                if not now - 5 <= stamp <= now + 1 or not 0 < px < 1 or not math.isfinite(sz) or sz <= 0:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            seen = trade_seen[coin]
            if tid in seen:
                continue
            seen[tid] = now
            if len(seen) > 4000:
                seen.pop(next(iter(seen)))
            history[coin].append(payload)
            for arm in arms.values():
                arm.on_trade(coin, payload, now)
        if now - last_step < 2:
            continue
        last_step = now
        data = {}
        for symbol, (stamp, (bids, asks)) in books.items():
            row = catalog.get(int(symbol[1:]) // 10)
            bid, bq = bids[0]
            ask, aq = asks[0]
            if now - stamp > 5 or not 0 < bid < ask < 1 or min(bq, aq) <= 0:
                continue
            flow = flow_metrics(history[symbol], now)
            sell, buy = flow_per_minute(flow, "sell"), flow_per_minute(flow, "buy")
            spread = 2e4 * (ask - bid) / (ask + bid)
            eligible = (row and before_event(row, now) and flow and flow["eligible"]
                        and spread <= spread_cap and min(bq * bid, aq * ask) >= nominal)
            data[symbol] = project_candidate(dict(market=symbol, bid=bid, ask=ask, book_updated_at=stamp,
                bids=bids, asks=asks, eligible=bool(eligible), bid_queue_tokens=bq, ask_queue_tokens=aq,
                volume_usd_1m=flow["volume_usd_1m"] if flow else 0,
                queue_proxy_sec=60 * max((bq + nominal / bid) / max(sell, 1e-9), (aq + nominal / ask) / max(buy, 1e-9)),
                sell_flow_into_bid_tokens_min=sell, buy_flow_tokens_min=buy), nominal, cap)
        candidates = [row for row in data.values() if row["eligible"]]
        if candidates:
            windows[int(now // WINDOW)] += 1
        for arm in arms.values():
            arm.step(now, candidates, data, history)
    coverage = sum(samples >= 150 for slot, samples in windows.items() if slot not in gaps)
    seconds = (last - first) if first is not None else 0
    reports = {}
    for name, arm in arms.items():
        summary = arm.summary()
        summary["volume_per_hour"] = summary["volume_usd"] * 3600 / seconds if seconds else 0
        summary["fills_per_hour"] = summary["fills"] * 3600 / seconds if seconds else 0
        reports[name] = summary
    return {"hours": seconds / 3600, "eligible_windows": coverage, "gap_windows": len(gaps),
            "sufficient": seconds >= 48 * 3600 and coverage >= 120,
            "basis": "Conservative maker trade print replay; no live execution evidence", "arms": reports}


def realized_report(folder):
    buckets = defaultdict(lambda: {"maker": defaultdict(float), "taker": defaultdict(float),
                                  "orders": set(), "fills": set(), "cancels": set(), "drains": [],
                                  "rotation_requests": set(), "dust_exits": set(),
                                  "drains_complete": set(),
                                  "heartbeats": set(), "groups": set(), "settings": set()})
    acks, seen = set(), set()
    for event in events(folder):
        data = event["data"]
        if event["kind"] == "order" and data.get("oid"):
            acks.add((data["session"], data["oid"]))
    for event in events(folder):
        kind, data = event["kind"], event["data"]
        if kind not in {"fill", "cancel", "session"}:
            continue
        window = int(data.get("stamp", event["t"] / 1e9) // WINDOW) * WINDOW
        row = buckets[(data.get("policy", "legacy"), window)]
        if kind == "session":
            row["heartbeats"].add(int(event["t"] / 1e9 // 4))
            row["groups"].add(data["group"])
            if "nominal" in data and "cap" in data:
                row["settings"].add((data["nominal"], data["cap"]))
            row["rotation_requests"].update([data["session"]] if data.get("rotation_requested") else [])
            if data.get("drain_duration") is not None:
                row["drains"].append(data["drain_duration"])
                row["drains_complete"].add(data["session"])
            if data.get("residual"):
                row["dust_exits"].add(data["session"])
            continue
        if kind == "cancel":
            row["cancels"].add((data["session"], data["oid"]))
            continue
        identity = event["market"], data["tid"], data["oid"]
        if (identity in seen or not data.get("tid") or not isinstance(data.get("crossed"), bool)
                or not (data.get("owned") or (data["session"], data["oid"]) in acks)):
            continue
        seen.add(identity)
        side = row["taker" if data.get("crossed") else "maker"]
        side["volume_usd"] += data["volume"]
        side["gross"] += data["gross"]
        side["fees"] += data["fee"]
        side["fills"] += 1
        row["orders"].add(data["oid"])
        row["fills"].add(identity)
    results = []
    for (policy, window), row in sorted(buckets.items()):
        for mode in ("maker", "taker"):
            side = row[mode]
            side["cost_per_million"] = ((side["fees"] - side["gross"]) * 1e6 / side["volume_usd"]
                                        if side["volume_usd"] else None)
        results.append({"policy": policy, "window": window, "maker": dict(row["maker"]), "taker": dict(row["taker"]),
            "maker_volume_per_hour": 6 * row["maker"]["volume_usd"], "fills_per_hour": 6 * len(row["fills"]),
            "filled_orders_per_hour": 6 * len(row["orders"]),
            "cancels_per_filled_order": len(row["cancels"]) / len(row["orders"]) if row["orders"] else None,
            "drain_seconds": row["drains"], "rotations_requested": len(row["rotation_requests"]),
            "dust_exits": len(row["dust_exits"]), "groups": sorted(row["groups"]),
            "heartbeats": len(row["heartbeats"]), "settings": sorted(row["settings"]),
            "filled_oids": sorted(row["orders"]),
            "rotation_ids": sorted(row["rotation_requests"]), "completed_drains": sorted(row["drains_complete"]),
            "dust_ids": sorted(row["dust_exits"])})
    return results


def promotion_report(folder):
    incomplete = {int(row["t"] / 1e9 // WINDOW) * WINDOW for row in events(folder) if row["kind"] == "gap"}
    periods = defaultdict(list)
    rows = [row for row in realized_report(folder) if row["heartbeats"] >= 120
            and row["window"] not in incomplete and len(row["groups"]) == 1]
    arms_by_window = defaultdict(set)
    for row in rows:
        arms_by_window[row["window"]].add(row["policy"])
    for row in rows:
        if len(arms_by_window[row["window"]]) == 1:
            periods[row["policy"]].append(row)

    def summarize(rows):
        sides = [row[mode] for row in rows for mode in ("maker", "taker")]
        volume = sum(side["volume_usd"] for side in sides)
        net = sum(side["gross"] - side["fees"] for side in sides)
        hours = len(rows) / 6
        drains = sorted(duration for row in rows for duration in row["drain_seconds"])
        requests = {sid for row in rows for sid in row["rotation_ids"]}
        completed = {sid for row in rows for sid in row["completed_drains"]}
        return {"volume": volume, "fills": sum(side["fills"] for side in sides),
                "groups": sorted({group for row in rows for group in row["groups"]}),
                "settings": sorted({setting for row in rows for setting in row["settings"]}),
                "hours": hours,
                "cost_per_million": -net * 1e6 / volume if volume else None,
                "maker_volume_per_hour": sum(row["maker"]["volume_usd"] for row in rows) / hours if hours else 0,
                "filled_orders_per_hour": len({oid for row in rows for oid in row["filled_oids"]}) / hours if hours else 0,
                "drain_p90": drains[math.ceil(.9 * len(drains)) - 1] if drains else None,
                "unconfirmed_drains": len(requests - completed),
                "dust_per_rotation": len({sid for row in rows for sid in row["dust_ids"]}) / len(requests) if requests else None}

    baseline, candidate = (summarize(periods[mode]) for mode in ("legacy", "adaptive"))
    enough = (all(row["volume"] >= 30_000 and row["fills"] >= 500 and len(row["groups"]) >= 2 for row in (baseline, candidate))
              and len(baseline["settings"]) == 1 and baseline["settings"] == candidate["settings"]
              and baseline["unconfirmed_drains"] == candidate["unconfirmed_drains"] == 0
              and all(row[key] is not None for row in (baseline, candidate)
                      for key in ("drain_p90", "dust_per_rotation", "cost_per_million")))
    gates = dict(
        maker_volume=enough and candidate["maker_volume_per_hour"] >= 1.10 * baseline["maker_volume_per_hour"],
        filled_orders=enough and candidate["filled_orders_per_hour"] >= baseline["filled_orders_per_hour"],
        cost=enough and candidate["cost_per_million"] <= max(400, baseline["cost_per_million"]),
        drains=enough and candidate["drain_p90"] <= 1.15 * baseline["drain_p90"],
        dust=enough and candidate["dust_per_rotation"] <= baseline["dust_per_rotation"])
    return {"baseline": baseline, "candidate": candidate, "sufficient": enough, "gates": gates,
            "eligible_for_review": enough and all(gates.values())}


def collect(folder, hours, side, nominal):
    from zeus.outcomes import catalog_snapshot
    from zeus.outcome_flow import scanner
    os.environ["ZEUS_OUTCOME_CAPTURE"] = str(folder)
    deadline = time.monotonic() + hours * 3600
    refresh_at = 0
    try:
        while time.monotonic() < deadline:
            if time.monotonic() >= refresh_at:
                scanner.configure(catalog_snapshot(force=True))
                refresh_at = time.monotonic() + 60
            scanner.snapshot(side, nominal)
            time.sleep(min(5, max(0, deadline - time.monotonic())))
    finally:
        scanner.close()
        if _journal:
            _journal.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("capture", "replay", "report", "promotion"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--hours", type=float, default=49)
    parser.add_argument("--side", choices=("yes", "no"), default="no")
    parser.add_argument("--nominal", type=float, default=50)
    parser.add_argument("--funds", type=float, default=120)
    parser.add_argument("--cap", type=float, default=120)
    parser.add_argument("--fee-bps", type=float, default=7.4, help="Simulation sell fee assumption")
    parser.add_argument("--spread-cap", type=float, default=10)
    args = parser.parse_args()
    if args.command == "capture":
        collect(args.directory, args.hours, args.side, args.nominal)
    else:
        if args.command == "report":
            result = realized_report(args.directory)
        elif args.command == "promotion":
            result = promotion_report(args.directory)
        else:
            result = replay(args.directory, args.nominal, args.funds, args.cap, args.fee_bps, args.side, args.spread_cap)
        print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    sys.modules["zeus.outcome_experiment"] = sys.modules[__name__]
    main()
