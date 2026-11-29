"""Outcome Auto estimates shared by selection, workers and offline evaluation."""
import math
import time
from pathlib import Path

from zeus.safety import read_json


MIN_NOTIONAL = 10.0


def account_policy(state_dir):
    if state_dir is None:
        return "legacy"
    try:
        mode = read_json(Path(state_dir) / "outcome-policy.json").get("mode")
    except (OSError, ValueError, AttributeError):
        return "legacy"
    return mode if mode in ("shadow", "adaptive") else "legacy"


def flow_per_minute(flow, side):
    if not flow or not flow["eligible"]:
        return 0.0
    recent = float(flow.get(side + "_tokens_1m", 0))
    recurring = float(flow.get(side + "_tokens_5m", 0)) / 5
    coverage = max(1/6, min(1, flow.get("active_bins_5m", 0) / 12))
    return min(recent, recurring) * coverage


def cycle_estimate(bid, ask, bid_queue, ask_queue, sell_flow, buy_flow, qty):
    if (not all(math.isfinite(x) for x in (bid, ask, bid_queue, ask_queue, sell_flow, buy_flow, qty))
            or not 0 < bid < ask < 1 or min(sell_flow, buy_flow, qty) <= 0
            or min(bid_queue, ask_queue) < 0):
        return None
    buy_sec = 60 * (bid_queue + qty) / sell_flow
    sell_sec = 60 * (ask_queue + qty) / buy_flow
    rate = min(2 * qty * bid * 60 / (buy_sec + sell_sec), 2 * min(sell_flow * bid, buy_flow * ask))
    return {"buy_sec": buy_sec, "sell_sec": sell_sec, "rate": rate}


def choose_size(nominal, capacity, bid, ask, bid_queue, ask_queue, sell_flow, buy_flow):
    base = math.floor(min(nominal, capacity) / bid)
    default = cycle_estimate(bid, ask, bid_queue, ask_queue, sell_flow, buy_flow, base)
    if not default or base * bid < MIN_NOTIONAL:
        return base, default
    best_qty, best = base, default
    for qty in sorted({math.floor(min(size, capacity) / bid) for size in (1.5 * nominal, 2 * nominal, capacity)}):
        if qty <= base:
            continue
        estimate = cycle_estimate(bid, ask, bid_queue, ask_queue, sell_flow, buy_flow, qty)
        if estimate and max(estimate["buy_sec"], estimate["sell_sec"]) <= 90:
            if estimate["rate"] >= default["rate"] * 1.10 and estimate["rate"] > best["rate"]:
                best_qty, best = qty, estimate
    return best_qty, best


def adaptive_rank(row, results, now):
    previous = results.get(row["market"], {})
    failures = min(3, previous.get("zero_fill_attempts", 0))
    penalty = 1 + failures * math.exp(-max(0, now - previous.get("updated_at", now)) / 1800)
    return (-row.get("executable_usd_min", 0) / penalty, -row.get("volume_usd_1m", 0), row["market"])


def project_candidate(row, nominal, ceiling):
    if "buy_flow_tokens_min" not in row:
        return row
    qty, estimate = choose_size(nominal, ceiling, row["bid"], row["ask"],
        row["bid_queue_tokens"], row["ask_queue_tokens"], row["sell_flow_into_bid_tokens_min"],
        row["buy_flow_tokens_min"])
    return {**row, "executable_usd_min": estimate["rate"] if estimate else 0,
            "projected_size_usd": qty * row["bid"]}


def rotation_gain(candidate, current, realized_rate, position_qty, now):
    if not candidate or not current or not math.isfinite(position_qty):
        return None
    if any(not -1 <= now - row.get("book_updated_at", 0) <= 5 for row in (candidate, current)):
        return None
    if not candidate.get("executable_usd_min") or position_qty > 0 and not current.get("buy_flow_tokens_min"):
        return None
    drain_sec = 60 * (current["ask_queue_tokens"] + position_qty) / current["buy_flow_tokens_min"] if position_qty > 0 else 0
    stay = realized_rate * 3
    move = candidate["executable_usd_min"] * max(0, 180 - 5 - drain_sec) / 60
    return move - stay, move >= max(stay * 1.20, stay + 10)


def expected_quote_value(levels, price, quantity, own, buy, trades, now, flow_cap):
    if not levels or quantity <= 0 or flow_cap <= 0:
        return None
    # Six depth levels are sufficient only when the order price is covered.
    if (buy and price < levels[-1][0]) or (not buy and price > levels[-1][0]):
        return None
    ahead = sum(q for px, q in levels if (px >= price if buy else px <= price))
    if any(px == price for px, _ in levels):
        ahead = max(0, ahead - own)
    reached = {}
    for trade in trades:
        try:
            stamp, px, qty = float(trade["time"]) / 1000, float(trade["px"]), float(trade["sz"])
            if (now - 60 <= stamp <= now and trade["side"] == ("A" if buy else "B")
                    and math.isfinite(qty) and qty > 0 and (px <= price if buy else px >= price)):
                reached[trade["tid"]] = qty
        except (KeyError, ValueError, TypeError):
            continue
    return price * min(quantity, max(0.0, min(sum(reached.values()), flow_cap) - ahead))


def confirm_rotation(group, market, better, now, observed_at=None):
    observed_at = now if observed_at is None else observed_at
    if not better:
        group.pop("adaptive_rotation_read", None)
        return False
    previous = group.get("adaptive_rotation_read")
    if previous and previous[0] == market and now - previous[1] <= 20:
        return now - previous[1] >= 5 and observed_at > previous[2]
    group["adaptive_rotation_read"] = (market, now, observed_at)
    return False
