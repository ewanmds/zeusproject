"""Opt-in Outcome Auto cost target. Estimates are per combined buy + sell volume."""
import math

from zeus.outcome_costs import net_edge_bps

TARGET = 170
# Allow one bp of adverse movement per round trip. This is an assumption,
# not a measured markout or a guarantee that both touches will execute.
BUFFER_BPS = 1.0
NO_MARKET = ("Boosted : aucun marché libre avec un coût estimé ≤ %g $/M "
             "et du flux dans les deux sens." % TARGET)


def estimated_cost(edge_bps):
    if not isinstance(edge_bps, (int, float)) or not math.isfinite(edge_bps):
        return None
    # Edge is relative to mid, traded notional is twice mid per token.
    return (BUFFER_BPS - edge_bps) * 50


def entry_allowed(bid, ask, fee_bps):
    try:
        return estimated_cost(net_edge_bps(bid, ask, fee_bps / 10000)) <= TARGET
    except (TypeError, ValueError, OverflowError):
        return False


def rank_markets(rows, order_usd, *, observed=False):
    """Rank executable flow at the requested size. Never enlarge the order."""
    from zeus.outcome_adaptive import cycle_estimate
    ranked = []
    for raw in rows:
        row = dict(raw)
        cost = estimated_cost(row.get("net_touch_edge_bps"))
        row["boosted_cost"] = cost
        speed = 0
        if not observed or row.get("auto_eligible"):
            try:
                bid = row["bid"]
                cycle = cycle_estimate(bid, row["ask"], row["bid_queue_tokens"],
                    row["ask_queue_tokens"], row["sell_flow_into_bid_tokens_min"],
                    row["buy_flow_tokens_min"], math.floor(order_usd / bid))
                speed = cycle["rate"] if cycle else 0
            except (TypeError, KeyError, ArithmeticError, ValueError):
                pass
            reason = ("Frais indisponibles" if cost is None else
                      "Coût estimé > %g $/M" % TARGET if cost > TARGET else
                      "Flux insuffisant" if not speed else "")
            row.update(auto_eligible=not reason, eligibility_reason=reason or "Admissible")
        if observed or row["auto_eligible"]:
            row["boosted_usd_min"] = speed
            ranked.append(row)
    ranked.sort(key=lambda r: (not r["auto_eligible"],
        -r["boosted_usd_min"] if r["auto_eligible"] else -r.get("volume_usd_1m", 0),
        r["boosted_cost"] if r["boosted_cost"] is not None else math.inf, r["market"]))
    for i, row in enumerate(ranked, 1):
        row["rank"] = i
    return ranked
