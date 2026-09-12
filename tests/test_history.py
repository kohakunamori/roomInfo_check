import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from pathlib import Path

from history import HistoryStore


class HistoryEventTests(unittest.TestCase):
    def test_recent_event_respects_cooldown_window(self):
        with TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")
            old = (datetime.now(timezone.utc) - timedelta(hours=30)).replace(
                microsecond=0
            ).isoformat()
            store.add_event("predictive_alert", note="old", ts=old)
            self.assertIsNone(store.recent_event("predictive_alert", hours=24))

            recent = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(
                microsecond=0
            ).isoformat()
            store.add_event("predictive_alert", note="recent", ts=recent)
            event = store.recent_event("predictive_alert", hours=24)
            self.assertIsNotNone(event)
            self.assertEqual(event["note"], "recent")
            self.assertEqual(store.latest_event("predictive_alert")["note"], "recent")

    def test_zero_cooldown_disables_recent_event_gate(self):
        with TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")
            store.add_event("predictive_alert", note="now")
            self.assertIsNone(store.recent_event("predictive_alert", hours=0))


if __name__ == "__main__":
    unittest.main()
