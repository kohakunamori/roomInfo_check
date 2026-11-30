import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


def _load_webapp():
    env = types.ModuleType("env")
    env.auth_novnc_url = "/vnc/"
    env.history_retain_days = 90
    env.online_browser_refresh = False
    env.online_session_file = ".session.json"
    env.web_auth_token = "expected-token"
    env.web_host = "127.0.0.1"
    env.web_port = 8080

    analytics = types.ModuleType("analytics")
    analytics.FORECAST_HISTORY_DAYS = 7
    analytics.forecast_availability = Mock(return_value={})

    auth_control = types.ModuleType("auth_control")
    auth_control.read_status = Mock(return_value={})
    auth_control.start_auth = Mock(return_value={})
    auth_control.stop_auth = Mock(return_value={})

    monitor_module = types.ModuleType("monitor")
    monitor_module.monitor = types.SimpleNamespace(
        query_once=Mock(return_value={}),
        last_status={},
        history=types.SimpleNamespace(),
    )

    settings_store = types.ModuleType("settings_store")
    settings_store.get_public = Mock(return_value={})
    settings_store.threshold = Mock(return_value=20.0)
    settings_store.predictive_days = Mock(return_value=3.0)
    settings_store.interval_minutes = Mock(return_value=60)
    settings_store.update = Mock(return_value={})

    schedule = types.ModuleType("schedule")
    schedule.clear = Mock()
    schedule.every = Mock()
    schedule.run_pending = Mock()

    stubs = {
        "env": env,
        "analytics": analytics,
        "auth_control": auth_control,
        "monitor": monitor_module,
        "settings_store": settings_store,
        "schedule": schedule,
    }
    spec = importlib.util.spec_from_file_location("webapp_security_under_test", ROOT / "webapp.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class WebAppSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.webapp = _load_webapp()
        cls.app = cls.webapp.create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="test-secret")

    def setUp(self):
        self.client = self.app.test_client()

    def test_login_always_redirects_to_the_dashboard(self):
        for target in (
            "https://attacker.example/steal",
            "//attacker.example/steal",
            "/safe-looking-path",
        ):
            with self.subTest(target=target):
                response = self.client.post(
                    f"/login?next={target}",
                    data={"token": "expected-token"},
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], "/")

    def test_query_api_returns_only_safe_status_fields(self):
        marker = "internal-stack-detail-marker"
        self.webapp.monitor.query_once.return_value = {
            "ok": False,
            "at": "2026-11-30T12:00:00",
            "session_valid": False,
            "message": f"Traceback: {marker}",
            "errors": [f"portal failure: {marker}"],
            "samples": [{"error": marker}],
        }

        response = self.client.post(
            "/api/query",
            headers={"Authorization": "Bearer expected-token"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "success": False,
                "data": {
                    "ok": False,
                    "at": "2026-11-30T12:00:00",
                    "session_valid": False,
                },
            },
        )
        self.assertNotIn(marker, response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
