import copy
import unittest

from signalclassifier.campaign_eta import estimate_remaining


def job(identifier, phase, topology="cnn", **config):
    return {"id": identifier, "profile_id": "rf-am-fm", "topology_id": topology,
            "phase": phase, "config": {"samples_per_class": 64, "epochs": 5, **config}}


def result(identifier, phase, seconds, topology="cnn", **config):
    return {**job(identifier, phase, topology, **config), "job_id": identifier,
            "status": "completed", "duration_seconds": seconds, "metrics": {"training_seconds": 80}}


class CampaignEtaTests(unittest.TestCase):
    def test_exact_measurements_use_own_profile_topology_phase_median_and_skip_confirmed_failures(self):
        jobs = [job("done", "baseline"), job("failed", "baseline"), job("future", "baseline")]
        results = [result("done", "baseline", 100), result("other-measurement", "baseline", 200),
                   {**result("failed", "baseline", 9999), "status": "failed"},
                   result("other-net", "baseline", 9000, topology="lstm")]
        original = copy.deepcopy((jobs, results))
        eta = estimate_remaining(jobs, results, 4)
        self.assertTrue(eta["available"])
        self.assertEqual((eta["lower_seconds"], eta["upper_seconds"]), (112.5, 225.))
        self.assertIn("Messung", eta["basis"])
        self.assertEqual((jobs, results), original)
        self.assertEqual(estimate_remaining(jobs[:2], results, 4)["upper_seconds"], 0)

    def test_optimization_scales_baseline_training_by_samples_and_epochs_with_overhead(self):
        jobs = [job("search", "optimization", samples_per_class=128, epochs=10)]
        eta = estimate_remaining(jobs, [result("baseline", "baseline", 100)], 2)
        # 80 s training × 2 samples × 2 epochs + 20 s non-training work.
        self.assertAlmostEqual(eta["lower_seconds"], .4 * 340)
        self.assertAlmostEqual(eta["upper_seconds"], 3 * 340)
        self.assertIn("N×Epochen", eta["basis"])
        self.assertIn("keine Garantie", eta["basis"])

    def test_final_test_uses_validation_overhead_or_wide_full_duration_fallback_and_adds_phase_barriers(self):
        baseline = result("baseline", "baseline", 100)
        finals = [job("test-1", "final_test"), job("test-2", "final_test")]
        eta = estimate_remaining(finals, [baseline], 2)
        self.assertEqual((eta["lower_seconds"], eta["upper_seconds"]), (5., 80.))
        baseline["metrics"] = {}
        fallback = estimate_remaining(finals, [baseline], 2)
        self.assertEqual((fallback["lower_seconds"], fallback["upper_seconds"]), (25., 400.))
        baseline["metrics"] = {"training_seconds": 80, "validation_seconds": 8}
        combined = estimate_remaining([job("search", "optimization"), *finals], [baseline], 2)
        self.assertEqual((combined["lower_seconds"], combined["upper_seconds"]), (42., 332.))

    def test_unknown_topology_is_not_estimated_from_other_models_and_cancelled_work_remains_open(self):
        jobs = [job("future-cnn", "optimization"), job("unseen-lstm", "optimization", topology="lstm")]
        known = [result("baseline", "baseline", 100)]
        unknown = estimate_remaining(jobs, known, 8)
        self.assertFalse(unknown["available"])
        self.assertIsNone(unknown["lower_seconds"])
        self.assertIsNone(unknown["upper_seconds"])
        self.assertIn("Fremde Netze", unknown["basis"])
        cancelled = {**result("future-cnn", "optimization", 1000), "status": "cancelled"}
        remaining = estimate_remaining(jobs[:1], [*known, cancelled], 0)
        self.assertTrue(remaining["available"])
        self.assertGreater(remaining["lower_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
