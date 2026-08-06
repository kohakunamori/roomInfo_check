import importlib.util
import json
import sys
import time
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


class FakeHistory:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.events = []
        self.samples = []

    def add_event(self, event_type, **kwargs):
        self.events.append((event_type, kwargs))

    def add_sample(self, **kwargs):
        sample = dict(kwargs)
        self.samples.append(sample)
        return sample

    def latest(self):
        return self.samples[-1] if self.samples else None

    def prune(self, **_kwargs):
        return None


def load_monitor_module():
    env = types.ModuleType("env")
    env.auth_novnc_url = "https://example.test/vnc/"
    env.history_db = "/tmp/roominfo-session-grace-test.db"
    env.history_recharge_delta = 1.0
    env.history_retain_days = 90
    env.password = None
    env.username = None
    env.web_public_url = "https://example.test/"

    get_info = types.ModuleType("getInfo")

    class FakeLogin:
        def __init__(self, *_args):
            pass

    get_info.UESTCLogin = FakeLogin

    email_send = types.ModuleType("emailSend")
    email_send.send_email = Mock(return_value=True)

    history = types.ModuleType("history")
    history.HistoryStore = FakeHistory

    settings = types.ModuleType("settings_store")
    settings.session_cooldown_hours = Mock(return_value=12.0)
    settings.recipients = Mock(return_value=[])
    settings.threshold = Mock(return_value=20.0)

    module_name = f"roominfo_monitor_test_{id(settings)}"
    module_path = Path(__file__).resolve().parents[1] / "monitor.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    with patch.dict(
        sys.modules,
        {
            "env": env,
            "getInfo": get_info,
            "emailSend": email_send,
            "history": history,
            "settings_store": settings,
        },
    ):
        spec.loader.exec_module(module)
    return module, settings


def make_service(module, settings, state_path):
    service = module.MonitorService.__new__(module.MonitorService)
    service.history = FakeHistory(state_path.with_name("history.db"))
    service._session_failure_state_path = state_path
    service._session_failure_started_ts = None
    service._last_session_alert_ts = 0.0
    service._recipient_emails = Mock(return_value=["recipient@example.test"])
    service._send_and_log = Mock(return_value=True)
    settings.session_cooldown_hours.return_value = 12.0
    return service


class SessionAlertGraceTests(unittest.TestCase):
    def test_first_failure_is_deferred_and_state_survives_restart(self):
        module, settings = load_monitor_module()
        with TemporaryDirectory() as directory:
            state_path = Path(directory) / "session_failure_state.json"
            service = make_service(module, settings, state_path)

            service._notify_session_invalid("ConnectTimeoutError")

            service._send_and_log.assert_not_called()
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertGreater(saved["failure_started_at"], 0)
            started_at = service._session_failure_started_ts

            restarted = make_service(module, settings, state_path)
            restarted._load_session_failure_state()
            self.assertEqual(restarted._session_failure_started_ts, started_at)
            restarted._notify_session_invalid("ConnectTimeoutError")
            restarted._send_and_log.assert_not_called()

    def test_alert_is_sent_after_grace_and_success_clears_window(self):
        module, settings = load_monitor_module()
        with TemporaryDirectory() as directory:
            state_path = Path(directory) / "session_failure_state.json"
            service = make_service(module, settings, state_path)
            service._session_failure_started_ts = time.time() - (12 * 3600 + 1)
            service._last_session_alert_ts = 0.0
            service._write_session_failure_state()

            service._notify_session_invalid("ConnectTimeoutError")
            service._send_and_log.assert_called_once()
            self.assertGreater(service._last_session_alert_ts, 0)

            service.login = Mock()
            service.login.is_session_valid.return_value = True
            service.login.query_room_info.return_value = {
                "room_name": "example-room",
                "remaining_amount": "example-amount",
                "remaining_electricity": "example-electricity",
                "source": "https://example.test/room",
            }
            service.load_subscriptions = Mock(
                return_value=[{"room_id": "000000", "email": None}]
            )

            result = service._query_once_unlocked(source="test", notify=False)

            self.assertTrue(result["ok"])
            self.assertIsNone(service._session_failure_started_ts)
            self.assertEqual(service._last_session_alert_ts, 0.0)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved,
                {"failure_started_at": None, "last_alert_at": None},
            )


if __name__ == "__main__":
    unittest.main()
