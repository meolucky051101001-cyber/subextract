"""Regression tests for SubExtract launcher.py cold-start health timeout & keep-alive."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import launcher


class _SlowHealthServer:
    def __init__(self, first_delay: float = 2.2, fail_once_after_ready: bool = False):
        self.first_delay = first_delay
        self.fail_once_after_ready = fail_once_after_ready
        self.calls = 0
        self.lock = threading.Lock()
        self.allow_ok = True
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/api/health":
                    self.send_response(404)
                    self.end_headers()
                    return
                with parent.lock:
                    parent.calls += 1
                    n = parent.calls
                if n == 1 and parent.first_delay > 0:
                    time.sleep(parent.first_delay)
                if parent.fail_once_after_ready and n == 2:
                    self.send_response(503)
                    self.end_headers()
                    return
                if not parent.allow_ok:
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


class LauncherColdStartTests(unittest.TestCase):
    def test_healthy_succeeds_across_slow_cold_start_and_ignores_proxy(self):
        with (
            _SlowHealthServer(first_delay=2.2) as srv,
            patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}),
        ):
            self.assertTrue(launcher.healthy(srv.port))

    def test_keep_alive_tolerates_transient_blip_and_exits_after_shutdown(self):
        with _SlowHealthServer(first_delay=0.0, fail_once_after_ready=True) as srv:
            # Call 1 = ok, Call 2 = 503 (transient), Call 3 = ok, then shut down -> exits cleanly
            def shutdown_later():
                for _ in range(50):
                    if srv.calls >= 3:
                        srv.allow_ok = False
                        return
                    time.sleep(0.05)

            stopper = threading.Thread(target=shutdown_later, daemon=True)
            stopper.start()
            launcher._keep_alive_loop(srv.port, None, interval=0.05, max_failures=2)
            stopper.join(timeout=2)
            # Must have survived call #2 failure and reached >= 5 calls (3 + 2 consecutive failures)
            self.assertGreaterEqual(srv.calls, 5)

    def test_headless_early_process_exit_returns_1_fast_without_messagebox(self):
        class DeadProc:
            def poll(self):
                return 1

        t0 = time.monotonic()
        with patch.object(launcher, "healthy", return_value=False), \
             patch.object(launcher.subprocess, "Popen", return_value=DeadProc()), \
             patch.object(launcher, "show_error") as mock_popup, \
             patch.object(sys, "argv", ["launcher.py", "--no-browser", "--keep-alive", "--port", "59123"]):
            code = launcher.main()
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 5.0, "Early server crash must not hang for 60 seconds")
        mock_popup.assert_not_called()

    def test_cold_start_main_keep_alive_returns_0_without_error_popup(self):
        with _SlowHealthServer(first_delay=2.0) as srv:
            class AliveProc:
                def poll(self):
                    return None

            call_count = {"n": 0}
            real_healthy = launcher.healthy

            def precheck_then_real(port, timeout=launcher.HEALTH_TIMEOUT_S):
                call_count["n"] += 1
                # First call is pre-launch check -> simulate server not started yet
                if call_count["n"] == 1:
                    return False
                return real_healthy(port, timeout=timeout)

            with patch.object(launcher, "healthy", side_effect=precheck_then_real), \
                 patch.object(launcher.subprocess, "Popen", return_value=AliveProc()), \
                 patch.object(launcher, "_keep_alive_loop") as mock_ka, \
                 patch.object(launcher, "show_error") as mock_popup, \
                 patch.object(sys, "argv", ["launcher.py", "--no-browser", "--keep-alive", "--port", str(srv.port)]):
                code = launcher.main()

            self.assertEqual(code, 0)
            mock_ka.assert_called_once()
            mock_popup.assert_not_called()

    def test_headless_invalid_port_never_shows_messagebox_and_logs_under_pythonw(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            for bad_port in ("notaport", "0", "70000"):
                with patch.object(launcher, "ROOT", fake_root), \
                     patch.object(launcher, "show_error") as mock_popup, \
                     patch.object(sys, "stderr", None), \
                     patch.object(sys, "argv", ["launcher.py", "--no-browser", "--keep-alive", "--port", bad_port]):
                    code = launcher.main()
                self.assertEqual(code, 2)
                mock_popup.assert_not_called()
            log_text = (fake_root / "data" / "server.log").read_text(encoding="utf-8")
            self.assertIn("--port", log_text)

    def test_headless_startup_failure_writes_server_log_when_stderr_is_none(self):
        import tempfile

        class DeadProc:
            def poll(self):
                return 1

        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            with patch.object(launcher, "ROOT", fake_root), \
                 patch.object(launcher, "healthy", return_value=False), \
                 patch.object(launcher.subprocess, "Popen", return_value=DeadProc()), \
                 patch.object(launcher, "show_error") as mock_popup, \
                 patch.object(sys, "stderr", None), \
                 patch.object(sys, "argv", ["launcher.py", "--no-browser", "--keep-alive", "--port", "59124"]):
                code = launcher.main()
            self.assertEqual(code, 1)
            mock_popup.assert_not_called()
            log_text = (fake_root / "data" / "server.log").read_text(encoding="utf-8")
            self.assertIn("[launcher]", log_text)
            self.assertIn("59124", log_text)


if __name__ == "__main__":
    unittest.main()
