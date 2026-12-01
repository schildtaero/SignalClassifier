"""Real spawned control jobs; shortened watchdog is injected only in tests."""
import time
import unittest

from signalclassifier.campaign_status import StepWatchdog
from signalclassifier.execution import cpu_benchmark_phase, execute_jobs
import test_execution as execution_fixtures


def short_watchdog(expected):
    value = StepWatchdog(expected)
    value.timeout_seconds = .4  # Production construction still enforces >=7200 s.
    return value


def semantic_control_runner(config, output, progress, **kwargs):
    mode = config["control_mode"]
    for epoch in range(60 if mode != "productive" else 20):
        time.sleep(.04)
        progress({"stage": "train", "epoch": epoch if mode == "productive" else 0,
                  "progress": epoch / 20 if mode == "productive" else .1})
        if mode == "coordination_without_progress":
            with cpu_benchmark_phase():
                time.sleep(.015)
    return {"control_mode": mode, "completed_epochs": epoch + 1}


class CampaignWatchdogTests(unittest.TestCase):
    def setUp(self):
        # Reuse the execution suite's simulated resource and per-job fixtures.
        self.fixture = execution_fixtures.ExecutionTests("test_normalize_and_conservative_gpu_cpu_ram_budget")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.execution = {"device": "cpu", "execution": {"mode": "serial", "cpu_threads": 1}}

    def execute(self, configs, runner, updates):
        jobs = self.fixture.jobs(configs)
        for job in jobs:
            job.update(stall_watchdog=True, expected_step_seconds=None)
        return execute_jobs(jobs, self.execution, updates.append, axis="campaign",
            _runner=runner, _resources=self.fixture.resources, _watchdog_factory=short_watchdog)

    def test_uncooperative_hang_times_out_and_next_job_runs_in_a_new_slot(self):
        updates = []
        started = time.monotonic()
        result = self.execute([{"hang": True}, {}], execution_fixtures.numerical_control_runner, updates)
        self.assertLess(time.monotonic() - started, 9)
        hung, following = result["outcomes"]
        self.assertEqual(hung["status"], "timed_out")
        self.assertIn("fachlichen Fortschritt", hung["error"])
        self.assertEqual(following["status"], "completed")
        self.assertNotEqual(hung["pid"], following["pid"])
        self.assertEqual(result["execution"]["timed_out_jobs"], 1)

    def test_repeated_worker_contacts_and_coordinator_heartbeats_do_not_hide_a_stall(self):
        updates = []
        result = self.execute([{"control_mode": "contacts_without_progress"}], semantic_control_runner, updates)
        outcome = result["outcomes"][0]
        self.assertEqual(outcome["status"], "timed_out", outcome)
        self.assertIn("fachlichen Fortschritt", outcome["error"])
        self.assertTrue(any(update.get("epoch") == 0 for update in updates))
        self.assertGreater(sum(update.get("stage") == "execution" for update in updates), 1)
        self.assertNotIn("report", outcome)

    def test_benchmark_wait_and_resume_do_not_reset_the_semantic_signature(self):
        updates = []
        result = self.execute([{"control_mode": "coordination_without_progress"}], semantic_control_runner, updates)
        outcome = result["outcomes"][0]
        self.assertEqual(outcome["status"], "timed_out", outcome)
        self.assertIn("fachlichen Fortschritt", outcome["error"])
        self.assertTrue(any(worker.get("watchdog", {}).get("paused_seconds", 0) > 0
            for update in updates for worker in update.get("execution_progress", {}).get("workers", [])))

    def test_genuine_epoch_progress_allows_total_job_time_above_stall_threshold(self):
        updates = []
        result = self.execute([{"control_mode": "productive"}], semantic_control_runner, updates)
        outcome = result["outcomes"][0]
        self.assertEqual(outcome["status"], "completed", outcome)
        self.assertEqual(outcome["report"]["completed_epochs"], 20)
        self.assertGreater(outcome["elapsed_seconds"], .4)
        self.assertEqual(StepWatchdog(None).timeout_seconds, 7200)
        self.assertEqual(StepWatchdog(3600).timeout_seconds, 14400)


if __name__ == "__main__":
    unittest.main()
