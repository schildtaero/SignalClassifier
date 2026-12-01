"""Readonly status process and watchdog; no training or hardware dependencies."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from signalclassifier.campaign_status import (
    CampaignStatusService, StepWatchdog, _StatusCache, write_status_snapshot,
)


class WatchdogTests(unittest.TestCase):
    def test_heartbeat_does_not_reset_semantic_timeout_and_expected_cost_is_frozen(self):
        watchdog = StepWatchdog(3600, clock=lambda: 0.)
        self.assertEqual(watchdog.observe({"stage": "train", "epoch": 0}, now=0)["timeout_seconds"], 14400)
        self.assertFalse(watchdog.heartbeat(now=14399)["timed_out"])
        self.assertTrue(watchdog.heartbeat(now=14400)["timed_out"])
        self.assertEqual(watchdog.snapshot(now=14401)["no_progress_seconds"], 14401)
        self.assertFalse(watchdog.observe({"epoch": 1, "stage": "train"}, now=14402)["timed_out"])
        self.assertEqual(watchdog.snapshot(now=14403)["expected_seconds"], 3600)
        unknown = StepWatchdog(clock=lambda: 0.)
        self.assertEqual(unknown.snapshot()["timeout_seconds"], 7200)

    def test_explicit_waits_are_visible_and_do_not_spend_active_stall_budget(self):
        watchdog = StepWatchdog(clock=lambda: 0.)
        signature = {"stage": "train", "epoch": 1}
        watchdog.observe(signature, now=0)
        watchdog.observe(signature, now=100, waiting_reason="paused_for_cpu_benchmark")
        waiting = watchdog.heartbeat(now=100000)
        self.assertTrue(waiting["waiting"])
        self.assertFalse(waiting["timed_out"])
        self.assertEqual(waiting["active_no_progress_seconds"], 100)
        self.assertEqual(waiting["waiting_reason"], "paused_for_cpu_benchmark")
        resumed = watchdog.observe(signature, now=100000)
        self.assertFalse(resumed["waiting"])
        self.assertEqual(resumed["paused_seconds"], 99900)
        self.assertFalse(watchdog.timed_out(now=107099))
        self.assertTrue(watchdog.timed_out(now=107100))

    def test_progress_can_continue_for_weeks_without_a_total_time_limit(self):
        watchdog = StepWatchdog(clock=lambda: 0.)
        for epoch in range(24 * 14):
            self.assertFalse(watchdog.observe(("train", epoch), now=epoch * 3600)["timed_out"])
            self.assertFalse(watchdog.timed_out(now=epoch * 3600 + 3599))
        for invalid in (-1, float("nan"), float("inf"), True, "5", 1e308):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                StepWatchdog(invalid)
        with self.assertRaises(ValueError):
            watchdog.observe("x" * 4097)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_atomic_snapshot_is_bounded_and_rejected_updates_preserve_previous_index(self):
        path = write_status_snapshot(self.root, {"campaigns": [{"id": "one", "stage": "train"}]})
        initial = path.read_bytes()
        self.assertEqual(json.loads(initial)["schema_version"], 1)
        for invalid in ([1], {"campaigns": [{}] * 17}, {"campaigns": [], "x": float("nan")},
                        {"campaigns": [], "text": "ü" * 40000}, {"schema_version": True}):
            with self.subTest(value_type=type(invalid).__name__), self.assertRaises(ValueError):
                write_status_snapshot(self.root, invalid)
            self.assertEqual(path.read_bytes(), initial)
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_blocked_file_io_does_not_block_independent_service_heartbeat(self):
        entered, release = threading.Event(), threading.Event()
        cache = _StatusCache(self.root / "status.json")

        class BlockedPath:
            def is_symlink(self):
                return False

            def stat(self):
                entered.set()
                release.wait(2)
                raise OSError("test filesystem stalled")

        cache.path = BlockedPath()
        reader = threading.Thread(target=lambda: cache._read(time.monotonic()), daemon=True)
        reader.start()
        try:
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            cache.tick(force=True)
            elapsed = time.monotonic() - started
            data = json.loads(cache.latest()[1])
            self.assertLess(elapsed, .2)
            self.assertEqual(data["service_sequence"], 1)
            self.assertTrue(data["controller_snapshot_stale"])
        finally:
            release.set()
            reader.join(2)
        self.assertFalse(reader.is_alive())

    def test_import_loads_no_runtime_or_numerical_framework(self):
        result = subprocess.run([sys.executable, "-c",
            "import sys; import signalclassifier.campaign_status; "
            "assert not any(k in sys.modules for k in ('signalclassifier.app','signalclassifier.ml','numpy','torch'))"],
            capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


class StatusServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = CampaignStatusService(self.root, origin="http://127.0.0.1:8090")
        self.addCleanup(self.service.close)
        self.service.publish({"controller_heartbeat_at": "frozen-controller-time", "last_progress_at": "semantic-time",
                              "active_campaign_id": "one", "campaigns": [{"id": "one", "status": "running", "stage": "train"}]})
        self.discovery = self.service.start()

    def connect(self, url=None, *, method="GET", origin="http://127.0.0.1:8090"):
        parts = urlsplit(url or self.discovery["snapshot_url"])
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3)
        headers = {} if origin is None else {"Origin": origin}
        connection.request(method, parts.path + ("?" + parts.query if parts.query else ""), headers=headers)
        return connection, connection.getresponse()

    def snapshot(self):
        connection, response = self.connect()
        try:
            self.assertEqual(response.status, 200)
            return json.loads(response.read())
        finally:
            connection.close()

    def wait_snapshot(self, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            result = self.snapshot()
            if predicate(result):
                return result
            time.sleep(.05)
        self.fail(f"Status condition was not reached: {result}")

    def test_separate_process_origin_token_readonly_and_idempotent_start(self):
        value = self.wait_snapshot(lambda item: item["snapshot"] is not None)
        self.assertNotEqual(value["service_pid"], os.getpid())
        self.assertEqual(value["snapshot"]["last_progress_at"], "semantic-time")
        self.assertEqual(self.discovery, self.service.start())
        self.assertNotIn(self.discovery["token"], (self.root / "campaigns/status.json").read_text())
        for url, origin, method, expected in (
            (self.discovery["snapshot_url"], "http://localhost:8090", "GET", 403),
            (self.discovery["snapshot_url"].replace(self.discovery["token"], "wrong"), None, "GET", 403),
            (self.discovery["snapshot_url"].replace(self.discovery["token"], "%C3%BC"), None, "GET", 403),
            (self.discovery["snapshot_url"], None, "GET", 200),
            (self.discovery["snapshot_url"], "http://127.0.0.1:8090", "POST", 405),
            (self.discovery["snapshot_url"], "http://127.0.0.1:8090", "OPTIONS", 204),
        ):
            with self.subTest(expected=expected, origin=origin, method=method):
                connection, response = self.connect(url, origin=origin, method=method)
                try:
                    self.assertEqual(response.status, expected)
                    if origin == "http://127.0.0.1:8090":
                        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin)
                    else:
                        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                    response.read()
                finally:
                    connection.close()

    def test_sse_keeps_independent_heartbeat_and_reconnect_gets_latest_full_snapshot(self):
        self.wait_snapshot(lambda item: item["snapshot"] is not None)
        connection, response = self.connect(self.discovery["url"])
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        events = []
        try:
            while len(events) < 3:
                line = response.fp.readline()
                if line.startswith(b"data: "):
                    events.append(json.loads(line[6:]))
        finally:
            connection.close()
        self.assertLess(events[0]["service_sequence"], events[-1]["service_sequence"])
        self.assertGreater(events[-1]["controller_snapshot_age_seconds"], events[0]["controller_snapshot_age_seconds"])
        self.assertEqual({event["snapshot"]["controller_heartbeat_at"] for event in events}, {"frozen-controller-time"})
        self.service.publish({"campaigns": [{"id": "two", "status": "completed"}], "last_progress_at": "new-progress"})
        latest = self.wait_snapshot(lambda item: item["snapshot"] and item["snapshot"].get("last_progress_at") == "new-progress")
        connection, response = self.connect(self.discovery["url"])
        try:
            while True:
                line = response.fp.readline()
                if line.startswith(b"data: "):
                    reconnected = json.loads(line[6:])
                    break
            self.assertEqual(reconnected["snapshot"], latest["snapshot"])
        finally:
            connection.close()

    def test_invalid_or_missing_controller_index_retains_last_good_snapshot_as_stale(self):
        valid = self.wait_snapshot(lambda item: item["snapshot"] is not None)
        path = self.root / "campaigns/status.json"
        path.write_text('{"campaigns":', encoding="utf-8")
        invalid = self.wait_snapshot(lambda item: item["snapshot_error"] is not None)
        self.assertTrue(invalid["controller_snapshot_stale"])
        self.assertEqual(invalid["snapshot"], valid["snapshot"])
        path.unlink()
        missing = self.wait_snapshot(lambda item: "nicht vorhanden" in (item["snapshot_error"] or ""))
        self.assertEqual(missing["snapshot"], valid["snapshot"])
        self.assertGreaterEqual(missing["controller_snapshot_age_seconds"], valid["controller_snapshot_age_seconds"])

    def test_slow_streams_have_bounded_client_count_and_json_remains_available(self):
        connections = []
        try:
            for _ in range(8):
                connection, response = self.connect(self.discovery["url"])
                self.assertEqual(response.status, 200)
                connections.append((connection, response))
            overflow, response = self.connect(self.discovery["url"])
            try:
                self.assertEqual(response.status, 429)
                response.read()
            finally:
                overflow.close()
            self.assertIn("service_heartbeat_at", self.snapshot())
        finally:
            for connection, _ in connections:
                connection.close()
        process = self.service._process
        self.service.close()
        self.assertIsNotNone(process.poll())
        self.service.close()


if __name__ == "__main__":
    unittest.main()
