"""Journal archiving and live-payload compaction. Filesystem only."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from zeus.journal_archive import archive_terminal_journals, build_history_index, load_history
from zeus.workspace.runtime import compact_sessions


def write_journal(root, session_id, *, started, confirmed=True, group=None):
    path = root / (session_id + ".json")
    record = {
        "session_id": session_id,
        "started": started,
        "cleanup_confirmed": confirmed,
        "config": {"auto_group_id": group} if group else {},
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


class JournalArchiveTests(unittest.TestCase):
    def test_old_terminal_journals_move_but_active_and_recent_stay(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = time.time()
            active = write_journal(root, "a" * 32, started=now - 86400,
                                   group="active-group")
            write_journal(root, "b" * 32, started=now - 86400,
                          group="active-group")
            unconfirmed = write_journal(root, "c" * 32, started=now - 86400,
                                        confirmed=False, group="live-group")
            recent = write_journal(root, "d" * 32, started=now - 60)
            old = [write_journal(root, f"{index:032x}", started=now - 100000 - index)
                   for index in range(105)]
            corrupt = root / ("e" * 32 + ".json")
            corrupt.write_text("{not json", encoding="utf-8")

            moved = archive_terminal_journals(
                root, active_groups={"active-group"}, keep_recent=100,
                recent_sec=3600, now=now)

            self.assertEqual(moved, 5)
            self.assertTrue(active.exists())
            self.assertTrue(unconfirmed.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(corrupt.exists())
            archived = list((root / "journal-archive").glob("*.json"))
            self.assertEqual(len(archived), 5)
            # The five oldest terminal journals are the ones archived.
            self.assertEqual({path.name for path in archived},
                             {path.name for path in old[-5:]})
            self.assertEqual(len(list(root.glob("*.json"))), 105)

    def test_unconfirmed_group_pins_its_old_confirmed_leg(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = time.time()
            old = write_journal(root, "1" * 32, started=now - 86400,
                                group="same-group")
            write_journal(root, "2" * 32, started=now - 10,
                          confirmed=False, group="same-group")
            moved = archive_terminal_journals(
                root, keep_recent=0, recent_sec=0, now=now)
            self.assertEqual(moved, 0)
            self.assertTrue(old.exists())


class HistoryIndexTests(unittest.TestCase):
    def test_history_index_aggregates_recent_hours_and_older_days(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = time.time()

            def leg(name, started, volume, net, fees, fills):
                stats = root / (name + "-stats.json")
                stats.write_text(json.dumps({
                    "volume_usd": volume, "net_pnl": net,
                    "fees": fees, "fills": fills, "started": started,
                }), encoding="utf-8")
                journal = root / (name + ".json")
                journal.write_text(json.dumps({
                    "session_id": name, "account_kind": "outcome",
                    "started": started, "cleanup_confirmed": True,
                    "stats_file": str(stats),
                    "config": {"auto_group_id": name},
                }), encoding="utf-8")

            leg("a" * 32, now - 300, 100, -1, 0.5, 4)
            leg("b" * 32, now - 400, 50, -0.5, 0.25, 2)
            leg("c" * 32, now - 3 * 86400, 900, 3, 1.5, 20)
            rows = build_history_index(root, now=now)
            recent = [row for row in rows if row["duration_sec"] == 3600]
            older = [row for row in rows if row["duration_sec"] == 86400]
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["volume_usd"], 150)
            self.assertEqual(recent[0]["net_pnl"], -1.5)
            self.assertEqual(recent[0]["fills"], 6)
            self.assertEqual(len(older), 1)
            self.assertEqual(older[0]["volume_usd"], 900)
            self.assertEqual(older[0]["net_pnl"], 3)
            self.assertTrue((root / "history-index.json").exists())
            self.assertEqual(len(load_history(root, 1, now=now)), 1)
            self.assertEqual(len(load_history(root, 7, now=now)), 2)


class SessionCompactionTests(unittest.TestCase):
    def test_live_rows_are_never_dropped_and_completed_quotes_are_stripped(self):
        sessions = [
            {"id": "live", "running": True, "cleanup_confirmed": False,
             "started": 1, "quotes": [{"bid": 1}]},
            {"id": "unconfirmed", "running": False, "cleanup_confirmed": False,
             "started": 2, "quotes": [{"bid": 2}]},
        ]
        sessions += [
            {"id": f"done-{index}", "running": False, "cleanup_confirmed": True,
             "started": index, "quotes": [{"bid": index}]}
            for index in range(150)
        ]
        compacted = compact_sessions(sessions, limit=100)
        ids = {session["id"] for session in compacted}
        self.assertIn("live", ids)
        self.assertIn("unconfirmed", ids)
        self.assertEqual(len(compacted), 102)
        self.assertEqual(compacted[0]["quotes"], [{"bid": 1}])
        done = [row for row in compacted if row["id"].startswith("done-")]
        self.assertTrue(all(row["quotes"] == [] for row in done))
        # Newest completed sessions win the bounded history.
        self.assertEqual({row["id"] for row in done},
                         {f"done-{index}" for index in range(50, 150)})


if __name__ == "__main__":
    unittest.main()
