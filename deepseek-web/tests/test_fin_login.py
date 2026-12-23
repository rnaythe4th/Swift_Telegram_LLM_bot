import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from fin_bridge import Dispatcher, Turns, validate
from fin_login import Maintenance
from uuid import uuid4


SCRIPT = textwrap.dedent("""
    import pathlib, sys, time
    here = pathlib.Path(__file__).parent
    if sys.argv[1] == "start":
        print("VNC on 172.22.122.235:15944. One-time password: test-pass", flush=True)
        while not (here / "stop").exists():
            time.sleep(0.05)
    elif sys.argv[1] == "finish":
        (here / "stop").touch()
        if (here / "fail").exists():
            print("Maintenance failed: Worker is still paused (loginRequired)")
            raise SystemExit(1)
        print("DeepSeek Web worker reports ready")
""")


class ManualClock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = self.root / "maintenance.py"
        self.script.write_text(SCRIPT)
        self.clock = ManualClock()
        self.login = Maintenance(self.script, clock=self.clock)
        self.addCleanup(self.login.close)

    def test_validate_login_operations(self):
        validate({"v": 1, "op": "login_start", "seconds": 480})
        validate({"v": 1, "op": "login_finish"})
        validate({"v": 1, "op": "login_status"})
        for header in (
            {"v": 1, "op": "login_start"},
            {"v": 1, "op": "login_start", "seconds": 30},
            {"v": 1, "op": "login_start", "seconds": "480"},
            {"v": 1, "op": "login_finish", "extra": 1},
        ):
            with self.subTest(header=header), self.assertRaises(ValueError):
                validate(header)
        with self.assertRaises(ValueError):
            validate({"v": 1, "op": "login_start", "seconds": 480}, news=True)

    def test_window_returns_one_time_credentials_and_reuses_active_session(self):
        first = self.login.start(480, timeout=5)
        self.assertEqual(first["status"], "maintenance")
        self.assertEqual((first["host"], first["port"], first["password"]),
                         ("172.22.122.235", 15944, "test-pass"))
        self.assertEqual(first["expiresIn"], 480)
        self.clock.value += 30
        second = self.login.start(480, timeout=5)
        self.assertEqual(second["password"], first["password"])
        self.assertEqual(second["expiresIn"], 450)

    def test_finish_reports_success_and_login_required(self):
        self.login.start(480, timeout=5)
        ready = self.login.finish(timeout=10)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(self.login.status()["status"], "closed")
        (self.root / "stop").unlink()
        (self.root / "fail").write_text("1")
        self.login.start(480, timeout=5)
        failed = self.login.finish(timeout=10)
        self.assertEqual(failed["status"], "loginRequired")

    def test_expired_window_is_closed_before_new_start(self):
        first = self.login.start(60, timeout=5)
        self.clock.value += 61
        self.assertEqual(self.login.status()["status"], "closed")
        if (self.root / "stop").exists():
            (self.root / "stop").unlink()
        second = self.login.start(60, timeout=5)
        self.assertEqual(second["status"], "maintenance")
        self.assertEqual(second["password"], first["password"])

    def test_dispatcher_routes_login_only_when_configured(self):
        class Login:
            def start(self, seconds):
                return {"version": 1, "status": "maintenance", "seconds": seconds}

            def finish(self):
                return {"version": 1, "status": "ready"}

            def status(self):
                return {"version": 1, "status": "closed"}

        health = lambda: {"status": "ready", "browserWarm": True, "supportsAttachments": True}
        dispatcher = Dispatcher(Turns(lambda: True), health, lambda *_: ("busy", None),
                                lambda: "binding", lambda: True, login=Login())
        self.addCleanup(dispatcher.stop.set)
        self.assertEqual(dispatcher.handle({"v": 1, "op": "login_start", "seconds": 480}, ())["seconds"], 480)
        self.assertEqual(dispatcher.handle({"v": 1, "op": "login_finish"}, ())["status"], "ready")
        self.assertEqual(dispatcher.handle({"v": 1, "op": "login_status"}, ())["status"], "closed")
        no_login = Dispatcher(Turns(lambda: True), health, lambda *_: ("busy", None),
                              lambda: "binding", lambda: True)
        self.addCleanup(no_login.stop.set)
        self.assertEqual(no_login.handle({"v": 1, "op": "login_start", "seconds": 480}, ())["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
