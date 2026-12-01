"""Targets preserve maker exits and survive rotations; no real orders."""
import tempfile
import time
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from zeus.session_targets import MARKET_CUTOFF_REASON, finish_reason, market_cutoff_reason
from zeus.outcome_flow import before_event, event_entry_cutoff
from zeus.outcome_rotation import OutcomeRotation
from zeus.bots.outcome_worker import build_config
from zeus.bots.worldcup import HyperliquidSpreadBot, MarketState, MarketSpec, SessionStats


class SessionTargetsTests(unittest.TestCase):
    def test_market_window_uses_earliest_known_deadline_and_stops_bids(self):
        row = {'category': 'sports', 'question_description': 'scheduledStart:20261203-0100',
               'description': 'resolutionDeadline:20270303-0100'}
        cutoff = datetime(2026, 12, 2, 22, tzinfo=timezone.utc).timestamp()
        self.assertEqual(event_entry_cutoff(row), cutoff)
        self.assertTrue(before_event(row, cutoff-1))
        self.assertFalse(before_event(row, cutoff))
        self.assertFalse(before_event(row, cutoff+5*3600))
        self.assertFalse(before_event({'category': 'sports'}, cutoff))
        self.assertEqual(event_entry_cutoff({'description': 'expiry:20261203-0100'}), cutoff)
        self.assertEqual(market_cutoff_reason(cutoff, cutoff), MARKET_CUTOFF_REASON)
        self.assertIsNone(finish_reason({'outcome_entry_cutoff': cutoff}, 0, cutoff))

    def test_auto_rotation_tracks_current_market_deadline_and_reselects_after_drain(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            current = {'session_id': 'second', 'market': '#102', 'running': True,
                       'cleanup_confirmed': False, 'phase': 'running', 'volume_usd': 10, 'fills': 1}
            owner = SimpleNamespace(procs={'second': {'stop_file': str(root/'stop')}},
                                    status=lambda: {'bots': [current]}, start=Mock(),
                                    held_outcome_markets=Mock(return_value=set()))
            rotation = OutcomeRotation(owner)
            now = time.time()
            config = {'selection_mode': 'auto', 'outcome_side': 'no', 'order_size_usd': 25}
            with patch.object(rotation, '_loop'):
                rotation.register({'session_id': 'first', 'market': '#101'},
                                  {**config, 'outcome_entry_cutoff': now-1})
                rotation.register(current, {**config, 'outcome_entry_cutoff': now+10}, 'first')
            rotation.assert_admission('first')
            rotation.tick(now+1)
            self.assertFalse((root/'drain.json').exists())
            rotation.tick(now+11)
            marker = json.loads((root/'drain.json').read_text())
            self.assertEqual(marker['reason'], MARKET_CUTOFF_REASON)
            self.assertTrue(marker['recover_auto'])
            self.assertEqual(rotation.groups['first']['state'], 'draining')
            owner.start.assert_not_called()
            current.update(running=False, cleanup_confirmed=True, phase='stopped')
            with patch('zeus.outcome_flow.scanner.snapshot', return_value={
                    'ready': True, 'candidates': [{'market': '#111', 'rank': 1}]}):
                rotation.tick(now+12)
            owner.start.assert_called_once()
            self.assertEqual(owner.start.call_args.kwargs['rotation_group'], 'first')
            rotation.close()

    def test_deadline_and_volume_include_prior_markets(self):
        self.assertIsNone(finish_reason({}, 10000, 1000))
        self.assertIsNone(finish_reason({'session_expires_at':1001}, 0, 1000))
        self.assertIn('duration',finish_reason({'session_expires_at':1000},None,1000))
        self.assertIsNone(finish_reason({'target_volume_usd':100,'session_volume_carry':70},29,1000))
        self.assertIn('volume',finish_reason({'target_volume_usd':100,'session_volume_carry':70},30,1000))

    def test_expired_bot_stops_bids_but_keeps_inventory_ask_passive(self):
        bot=HyperliquidSpreadBot.__new__(HyperliquidSpreadBot)
        bot.cfg=build_config({'market':'#101','order_size_usd':25,'max_position_usd':200,'exec_mode':'maker',
            'selection_mode':'auto','two_sided':True,'outcome_entry_cutoff':time.time()-1},None)
        bot.stats=SessionStats();bot.available_usdc=100;bot.funds=None
        st=MarketState(MarketSpec('#101',0,balance_coin='+101'),position=25,available_position=25)
        st.update_bbo(.4,.40001)
        plan=bot.bilateral_requests(st)
        self.assertNotIn(True,plan);self.assertIn(False,plan)
        self.assertEqual(plan[False]['order_type'],{'limit':{'tif':'Alo'}})
        self.assertGreaterEqual(plan[False]['sz']*plan[False]['limit_px'],10)
        self.assertLess(plan[False]['sz']*plan[False]['limit_px'],25) # Final residual exit, no new minimum order.

    def test_target_finishes_without_scanner_or_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            row={'session_id':'one','running':True,'cleanup_confirmed':False,'phase':'running',
                 'market':'#101','volume_usd':100,'fills':2}
            owner=SimpleNamespace(procs={'one':{'stop_file':str(Path(folder)/'stop')}},
                                  status=Mock(side_effect=lambda:{'bots':[row]}),start=Mock())
            rotation=OutcomeRotation(owner)
            with patch.object(rotation,'_loop'):
                rotation.register({'session_id':'one'},{'selection_mode':'auto','target_volume_usd':100,'order_size_usd':25})
            with patch('zeus.outcome_flow.scanner.snapshot') as scan:
                rotation.tick();scan.assert_not_called();owner.start.assert_not_called()
                self.assertTrue((Path(folder)/'drain.json').exists())
                self.assertEqual(rotation.groups['one']['state'],'finishing')
                row.update(running=False,cleanup_confirmed=True)
                rotation.tick();self.assertTrue(rotation.groups['one']['cancelled'])
            rotation.close()

    def test_expiry_blocks_final_replacement_admission(self):
        rotation=OutcomeRotation(SimpleNamespace())
        rotation.groups['old']={'cancelled':False,'config':{'session_expires_at':time.time()-1}}
        with self.assertRaises(RuntimeError):rotation.assert_admission('old')


if __name__=='__main__':unittest.main()
