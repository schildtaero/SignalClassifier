"""Campaign control, durable execution and HTTP integration without RF or upload."""
from __future__ import annotations

import copy
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from signalclassifier import ml
from signalclassifier.app import create_app
from signalclassifier.campaigns import CampaignManager, compact_summary, normalize_config, read_json, status_index, write_json
from signalclassifier.campaign_lease import acquire, identity, owner
from signalclassifier.db import Store
from signalclassifier.sigmf import SigMFWriter


def orphan_controller(root):
    os.setsid()
    lease = acquire(root)
    write_json(Path(root) / "campaigns" / "controller.json", identity("d"*32))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    write_json(Path(root) / "orphan.json", {"pid": child.pid})
    time.sleep(60)
    lease.close()


def fixtures(root):
    (root / "recordings").mkdir(parents=True, exist_ok=True)
    for label in ("AM", "FM"):
        for index in range(3):
            writer = SigMFWriter(root / "recordings" / f"{label}-{index}", 256000, 433.92e6,
                extra={"signalclassifier:label": label, "signalclassifier:label_verified": True,
                       "signalclassifier:group_id": "same-session", "sc:origin_recording_id": f"{label}-root-{index}"})
            writer.append(ml.generate_signal(label, 1024, seed=index+(10 if label == "FM" else 0)))
            writer.close()


def tiny_config():
    return {"segment_lengths": [256], "optimization_top_k": 1, "optimization_trials": 1,
            "epochs": 1, "samples_per_class": 12, "device": "cpu", "execution": {"mode": "serial"},
            "github_publication": {"enabled": False}}


class CampaignControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_strict_defaults_and_no_total_time_budget(self):
        config = normalize_config({})
        self.assertEqual(config["optimization_top_k"], 10)
        self.assertEqual(config["optimization_trials"], 30)
        self.assertTrue(config["allow_same_session"])
        self.assertTrue(config["github_publication"]["enabled"])
        self.assertNotIn("timeout_seconds", config)
        for values in ({"optimization_top_k": 11}, {"optimization_trials": True}, {"allow_same_session": "true"},
                       {"segment_lengths": [0]}, {"timeout_seconds": 10}, {"device": "fake"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                normalize_config(values)
        self.assertEqual(len(normalize_config({"segment_lengths": [256, 512, 1024, 2048, 4096, 8192, 16384, 32768]})["segment_lengths"]), 8)

    def test_held_os_lease_is_adopted_and_prevents_another_start(self):
        manager = CampaignManager(self.root)
        self.addCleanup(manager.close)
        identifier = "a"*32
        folder = manager.root / identifier
        folder.mkdir()
        write_json(folder / "summary.json", {"id": identifier, "status": "running", "created_at": "2026-12-01"})
        lease = acquire(self.root)
        self.addCleanup(lease.close)
        write_json(manager.root / "controller.json", identity(identifier))
        self.assertEqual(owner(self.root)["id"], identifier)
        restarted = CampaignManager(self.root)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.active()["id"], identifier)
        self.assertEqual(restarted.summaries()["campaigns"][0]["status"], "running")
        with self.assertRaisesRegex(ValueError, "bereits"):
            restarted.start(tiny_config(), [])
        lease.close()
        self.assertIsNone(owner(self.root))

    def test_restart_marks_dead_runs_interrupted_and_reaper_cannot_touch_a_new_attempt(self):
        manager = CampaignManager(self.root)
        self.addCleanup(manager.close)
        folder = manager.root / ("b"*32)
        folder.mkdir()
        write_json(folder / "summary.json", {"id": folder.name, "status": "running", "created_at": "2026-12-01"})
        restored = CampaignManager(self.root)
        self.addCleanup(restored.close)
        self.assertEqual(restored.summaries()["campaigns"][0]["status"], "interrupted")
        old = unittest.mock.Mock()
        new = unittest.mock.Mock()
        restored._process = new
        write_json(folder / "summary.json", {"id": folder.name, "status": "resuming"})
        restored._reap(old, folder.name)
        self.assertEqual(read_json(folder / "summary.json")["status"], "resuming")
        restored._process = None

    def test_dead_controller_workers_are_reclaimed_before_another_campaign(self):
        import psutil
        process = multiprocessing.get_context("spawn").Process(target=orphan_controller, args=(str(self.root),))
        process.start()
        try:
            deadline = time.monotonic()+10
            while not (self.root / "orphan.json").is_file() and time.monotonic() < deadline:
                time.sleep(.025)
            self.assertTrue((self.root / "orphan.json").is_file())
            pid = read_json(self.root / "orphan.json")["pid"]
            process.kill()
            process.join(timeout=3)
            manager = CampaignManager(self.root)
            self.addCleanup(manager.close)
            try:
                orphan = psutil.Process(pid)
                self.assertEqual(orphan.status(), psutil.STATUS_ZOMBIE)
            except psutil.NoSuchProcess:
                pass
            self.assertIsNone(manager.active())
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=3)

    def test_compact_index_retains_active_run_and_never_copies_historical_reports(self):
        entries = []
        for index in range(30):
            entries.append({"id": str(index), "created_at": str(index).zfill(3), "status": "completed",
                "counts": {"completed": 2}, "report": {"huge": "x"*100000}, "workers": [{"huge": "x"*5000}]*8,
                "publication": {"status": "published", "files": ["x"*1000]*200}})
        entries[0]["status"] = "running"
        entries[0]["workers"] = [{"pid": 1}]
        frame = status_index(entries, "0", "2026-12-01")
        self.assertEqual(frame["campaigns"][0]["id"], "0")
        self.assertEqual(len(frame["campaigns"]), 16)
        self.assertLess(len(json.dumps(frame).encode()), 65536)
        self.assertEqual(frame["omitted_count"], 14)
        self.assertNotIn("report", compact_summary(entries[1]))
        self.assertNotIn("workers", compact_summary(entries[1]))
        self.assertNotIn("files", compact_summary(entries[1])["publication"])

    def test_rewritten_index_does_not_fake_a_new_controller_heartbeat(self):
        from signalclassifier.campaign_status import controller_age
        from datetime import datetime
        stamp = datetime.fromisoformat("2026-12-01T10:00:00+00:00").timestamp()
        frame = {"active_campaign_id": "one", "controller_heartbeat_at": "2026-12-01T10:00:00+00:00"}
        self.assertEqual(controller_age(frame, .1, stamp+3600), 3600)
        self.assertEqual(controller_age({**frame, "active_campaign_id": None}, .1, stamp+3600), .1)

    def test_cpu_baseline_does_not_disable_gpu_discovery_for_other_campaign_jobs(self):
        from signalclassifier.campaign_worker import Coordinator
        manager = CampaignManager(self.root)
        self.addCleanup(manager.close)
        config = {**tiny_config(), "device": "auto"}
        with patch.object(manager, "_launch"):
            summary = manager.start(config, [])
        controller = Coordinator(self.root, summary["id"])
        jobs = [{"id": str(index), "profile_id": "same", "topology_id": name, "phase": "baseline",
                 "trial": None, "result_path": "not-read", "output_dir": str(self.root / name),
                 "config": {"device": device, "classes": ["AM", "FM"], "segment_length": length}}
                for index, (name, device, length) in enumerate((("feature-lda", "cpu", 256), ("iq-cnn-16", "auto", 1024)))]
        def fake(jobs, base, *args, **kwargs):
            self.assertEqual(base["device"], "auto")
            self.assertEqual(base["segment_lengths"], [1024])
            self.assertEqual(jobs[0]["config"]["device"], "cpu")
            return {"outcomes": [{"status": "failed", "error": "deliberate fixture failure"} for _ in jobs]}
        with patch("signalclassifier.execution.execute_jobs", side_effect=fake):
            rows = controller.execute(jobs, "baseline")
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(controller.campaign["failures"]), 2)

    def test_real_campaign_finishes_then_reuses_completed_jobs_and_detects_changed_sources(self):
        fixtures(self.root)
        manager = CampaignManager(self.root)
        self.addCleanup(manager.close)
        topologies = [row for row in ml.list_topologies() if row["id"] == "feature-lda"]
        summary = manager.start(tiny_config(), topologies)
        identifier = summary["id"]

        def finish():
            deadline = time.monotonic()+60
            while manager.active() and time.monotonic() < deadline:
                time.sleep(.025)
            self.assertIsNone(manager.active(), "Isolated campaign must reach a terminal state")
            if manager._reap_thread:
                manager._reap_thread.join(timeout=3)
            return manager.detail(identifier)

        detail = finish()
        self.assertEqual(detail["status"], "completed", detail.get("failures"))
        self.assertEqual([row["phase"] for row in detail["results"]], ["baseline", "optimization", "final_test", "registration"])
        self.assertTrue(all(row["status"] == "completed" for row in detail["results"]))
        self.assertEqual(len(Store(self.root / "library.sqlite3").all("model")), 1)
        self.assertEqual(len(detail["selection"]), 1)
        final = read_json(next(row for row in detail["results"] if row["phase"] == "final_test")["report_path"])["report"]
        self.assertEqual(final["final_test_evaluations"], 1)
        self.assertIsNotNone(final["metrics"]["accuracy"])
        paper = manager.paper_files(identifier)
        self.assertIn("campaign.json", paper)
        joined = b"".join(paper.values())
        self.assertNotIn(str(self.root).encode(), joined)
        self.assertFalse(any(name.endswith((".pt", ".sigmf-data")) for name in paper))
        jobs = sorted(str(path) for path in (manager.root / identifier / "jobs").glob("*/attempt-*"))
        original_costs = {row["job_id"]: row["duration_seconds"] for row in detail["results"]}
        path = manager.root / identifier / "summary.json"
        write_json(path, {**read_json(path), "status": "interrupted"})
        manager.resume(identifier)
        resumed = finish()
        self.assertEqual(resumed["status"], "completed", resumed.get("failures"))
        self.assertEqual(jobs, sorted(str(p) for p in (manager.root / identifier / "jobs").glob("*/attempt-*")))
        self.assertEqual(original_costs, {row["job_id"]: row["duration_seconds"] for row in resumed["results"]})
        metadata = self.root / "recordings" / "AM-0.sigmf-meta"
        document = read_json(metadata)
        document["global"]["core:description"] = "changed after the immutable inventory"
        write_json(metadata, document)
        write_json(path, {**read_json(path), "status": "interrupted"})
        manager.resume(identifier)
        rejected = finish()
        self.assertEqual(rejected["status"], "failed")
        self.assertTrue(any("verändert" in row.get("error", "") for row in rejected["failures"]))


class CampaignApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = create_app(self.root)
        self.rt = self.app.state.runtime
        self.context = TestClient(self.app)
        self.client = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)

    def test_admission_is_background_and_hot_status_uses_only_small_snapshot(self):
        with patch.object(self.rt.campaigns, "_launch") as launch, \
             patch.object(self.rt, "recordings", side_effect=AssertionError("no inventory on the request thread")):
            response = self.client.post("/api/campaigns", json=tiny_config())
        self.assertEqual(response.status_code, 200, response.text)
        launch.assert_called_once()
        summary = response.json()
        self.assertEqual(summary["status"], "queued")
        with patch.object(self.rt.campaigns, "active", return_value={**summary, "base_counts": {"recordings": 554, "labels": 554}}), \
             patch.object(self.rt.capture, "list_recordings", side_effect=AssertionError("no IQ archive scan in hot status")):
            status = self.client.get("/api/status").json()
            self.assertEqual(status["counts"]["recordings"], 554)
            self.assertEqual(status["counts_scope"], "campaign_inventory_snapshot")
            self.assertEqual(self.client.post("/api/experiments", json={}).status_code, 409)

    def test_discovery_and_fallback_are_small_and_never_return_reports(self):
        response = self.client.get("/api/campaigns")
        self.assertEqual(response.status_code, 200, response.text)
        stream = response.json()["status_stream"]
        self.assertIn("/events?token=", stream["url"])
        self.assertEqual(stream["fallback_url"], "/api/campaigns/status")
        with patch.object(self.rt.campaigns, "detail", side_effect=AssertionError("no report loading")):
            frame = self.client.get(stream["fallback_url"]).json()
        self.assertTrue(frame["fallback"])
        self.assertEqual(frame["schema_version"], 1)
        self.assertTrue(frame["service_instance_id"].startswith("api-"))
        self.assertLess(len(json.dumps(frame)), 65536)

    def test_active_manual_experiment_blocks_campaign_and_resume(self):
        self.rt.store.put("experiment", "one", {"status": "queued", "report": {"archive": "x"*10000}})
        with patch.object(self.rt.campaigns, "start", side_effect=AssertionError("must not launch")), \
             patch.object(self.rt.campaigns, "resume", side_effect=AssertionError("must not resume")):
            self.assertEqual(self.client.post("/api/campaigns", json=tiny_config()).status_code, 409)
            self.assertEqual(self.client.post("/api/campaigns/"+"a"*32+"/resume").status_code, 409)


if __name__ == "__main__":
    unittest.main()
