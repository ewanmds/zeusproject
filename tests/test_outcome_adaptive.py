import tempfile
import json
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from test_outcome_maker_exit import make_bot
from zeus.bots.worldcup import MarketSpec, MarketState
from zeus.outcome_adaptive import account_policy, adaptive_rank, choose_size, confirm_rotation, rotation_gain
from zeus.outcome_experiment import CaptureJournal, PaperOrder, promotion_report, realized_report, replay
from zeus.process_control import OutcomeFunds
from zeus.safety import atomic_json


class AdaptiveOutcomeTests(unittest.TestCase):
    def test_policy_is_opt_in_per_tenant(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(account_policy(folder), "legacy")
            path = Path(folder) / "outcome-policy.json"
            for value in ("adaptive", "shadow", "invalid"):
                atomic_json(path, {"mode": value})
                self.assertEqual(account_policy(folder), value if value != "invalid" else "legacy")

    def test_quote_growth_requires_exit_speed_and_stays_inside_the_cap(self):
        qty, estimate = choose_size(50, 120, .5, .5001, 100, 100, 500, 500)
        self.assertEqual(qty, 240)
        self.assertLessEqual(estimate["sell_sec"], 90)
        qty, _ = choose_size(50, 120, .5, .5001, 100, 100, 500, 50)
        self.assertEqual(qty, 100)
        qty, estimate = choose_size(50, 30, .5, .5001, 100, 100, 0, 0)
        self.assertEqual((qty, estimate), (60, None))

    def test_peer_budget_only_counts_other_live_groups_once(self):
        with tempfile.TemporaryDirectory() as folder:
            left, peer, successor, done = [OutcomeFunds(folder, "0xABC", sid) for sid in ("a", "b", "c", "d")]
            left.opening_claim("left", 50)
            peer.opening_claim("right", 50)
            successor.opening_claim("right", 40)
            done.opening_claim("done", 55)
            done.opening_claim("done", 0)
            self.assertEqual(left.peer_opening_usdc("left"), 50)

    def test_rotation_gain_is_net_of_exit_time_and_needs_repeated_reads(self):
        now = time.time()
        options = {"market": "#101", "executable_usd_min": 80, "book_updated_at": now}
        current = {"book_updated_at": now, "buy_flow_tokens_min": 100, "ask_queue_tokens": 100}
        self.assertTrue(rotation_gain(options, current, 40, 0, now)[1])
        self.assertFalse(rotation_gain(options, current, 40, 100, now)[1])
        self.assertIsNone(rotation_gain(options, current, 40, 0, now + 6))
        group = {}
        self.assertFalse(confirm_rotation(group, "#101", True, now))
        self.assertFalse(confirm_rotation(group, "#101", True, now + 3))
        self.assertFalse(confirm_rotation(group, "#201", True, now + 6))
        self.assertTrue(confirm_rotation(group, "#201", True, now + 11))
        self.assertFalse(confirm_rotation(group, "#201", True, now + 11, observed_at=now + 6))

    def test_shadow_never_changes_the_executable_quote_and_adaptive_respects_peers(self):
        bot = make_bot(order_size_usd=50, max_position_usd=120)
        bot.available_usdc = 120
        bot.funds = Mock()
        bot.funds.reserved_usdc.return_value = 0
        bot.funds.peer_opening_usdc.return_value = 20
        bot._adaptive_flow = Mock(return_value=(600, 600))
        st = MarketState(MarketSpec("#101", 0))
        st.update_bbo(.5, .5001)
        st.book_bids, st.book_asks = [(.5, 100)], [(.5001, 100)]
        st.book_depth_ts = time.time()
        baseline = bot.bilateral_requests(st)
        bot.cfg.outcome_policy = "shadow"
        self.assertEqual(bot.bilateral_requests(st), baseline)
        self.assertEqual(st.adaptive_shadow["bid_qty"], 200)
        bot.cfg.outcome_policy = "adaptive"
        req = bot.bilateral_requests(st)[True]
        self.assertEqual(req["limit_px"], st.bid)
        self.assertEqual(req["order_type"], {"limit": {"tif": "Alo"}})
        self.assertEqual(req["sz"] * req["limit_px"], 100)
        st.book_depth_ts -= 20
        self.assertEqual(bot.bilateral_requests(st), baseline)

    def test_zero_fill_history_affects_primary_rank(self):
        now = time.time()
        slow = {"market": "#101", "executable_usd_min": 100, "volume_usd_1m": 1000}
        better = {"market": "#201", "executable_usd_min": 60, "volume_usd_1m": 100}
        recent = {"#101": {"zero_fill_attempts": 2, "updated_at": now}}
        self.assertLess(adaptive_rank(better, recent, now), adaptive_rank(slow, recent, now))

    def test_paper_quote_only_fills_after_aggressive_trades_clear_the_queue(self):
        order = PaperOrder(True, .5, 30, 50, 1, 0)
        self.assertEqual(order.trade({"px": ".50", "sz": "90", "side": "B"}), 0)
        self.assertEqual(order.trade({"px": ".51", "sz": "90", "side": "A"}), 0)
        self.assertEqual(order.trade({"px": ".50", "sz": "40", "side": "A"}), 0)
        self.assertEqual(order.trade({"px": ".50", "sz": "25", "side": "A"}), 15)
        self.assertEqual(order.qty, 15)

    def test_report_attributes_out_of_order_ack_and_deduplicates_fill(self):
        with tempfile.TemporaryDirectory() as folder:
            log = CaptureJournal(folder)
            payload = dict(session="a", policy="legacy", oid=99, tid=1, volume=50, crossed=False,
                           gross=-.01, fee=.02, stamp=time.time(), owned=False)
            log.submit("fill", "#101", payload)
            log.submit("fill", "#101", payload)
            log.submit("order", "#101", {"session": "a", "oid": 99})
            log.submit("fill", "#101", dict(payload, oid=100, tid=2))
            log.close()
            report = realized_report(folder)
            self.assertEqual(len(report), 1)
            self.assertEqual(report[0]["maker"]["volume_usd"], 50)
            self.assertEqual(report[0]["maker"]["fills"], 1)
            self.assertEqual(report[0]["maker"]["cost_per_million"], 600)
            self.assertFalse(promotion_report(folder)["eligible_for_review"])

    def test_replay_applies_the_same_public_events_to_all_arms_without_promotion(self):
        with tempfile.TemporaryDirectory() as folder:
            base = 1800000000
            records = []

            def event(t, kind, market, data):
                records.append(json.dumps(dict(t=int(t * 1e9), kind=kind, market=market, data=data)))

            event(base, "catalog", "", [{"id": 10, "category": "crypto"}])
            for i in range(1, 300):
                now = base + i
                event(now, "book", "#101", {"time": now * 1000, "levels": [
                    [{"px": ".50", "sz": "120"}], [{"px": ".5001", "sz": "120"}]]})
                if i % 5 == 0:
                    event(now + .1, "trade", "#101", {"tid": i, "time": now * 1000, "sz": 300,
                            "side": "B" if i % 10 == 0 else "A", "px": .5001 if i % 10 == 0 else .5})
            Path(folder, "outcome-0003000000-1.jsonl").write_text("\n".join(records), encoding="utf-8")
            result = replay(folder, nominal=50, funds=120, cap=120, fee_bps=7.4, side="no", spread_cap=10)
            self.assertFalse(result["sufficient"])
            self.assertTrue(all(arm["fills"] > 0 for arm in result["arms"].values()))
