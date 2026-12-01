import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np

from signalclassifier import ml, sigmf
from signalclassifier.sigmf import SigMFWriter
from tests.test_ml import inline_execution


def seal(plan):
    value = copy.deepcopy(plan)
    value.pop("sha256", None)
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return {**value, "sha256": hashlib.sha256(encoded).hexdigest()}


class CampaignMLTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.entries, rows = [], []
        for label_index, label in enumerate(("AM", "FM")):
            for index, split in enumerate(("train", "validation", "test")):
                identifier = f"{label}-{index}"
                writer = SigMFWriter(self.root / identifier, 256000, 100e6,
                    extra={"sc:session_id": "session-" + identifier, "sc:origin_recording_id": "origin-" + identifier})
                writer.append(ml.generate_signal(label, length=2048, seed=10 + index + label_index * 100))
                path = writer.close()
                self.entries.append({"id": identifier, "metadata_path": str(path), "label": label, "verified": True,
                                     "group_id": "session-" + identifier})
                rows.append({"recording_id": identifier, "group_id": "global-" + identifier,
                             "split": split, "sample_starts": [0, 1024]})
        self.plan = seal({"schema_version": 1, "anchor_samples": 1024, "recordings": rows})
        ml._recording_content_digest.cache_clear()

    def config(self, **values):
        return {"source": "recordings", "recordings": self.entries, "dataset_plan": self.plan,
                "segment_length": 512, "segment_lengths": [512], "samples_per_class": 12,
                "topology_id": "feature-lda", "epochs": 1, "batch_size": 4,
                "snr_db": [10, 20], "jitter": [0], "device": "cpu", **values}

    def mutate(self, entry, update):
        path = Path(entry["metadata_path"])
        value = json.loads(path.read_text())
        update(value["global"])
        path.write_text(json.dumps(value))

    def test_strict_plan_hash_schema_bounds_and_no_numeric_preflight_reads(self):
        with mock.patch.object(sigmf, "read_recording", side_effect=AssertionError("metadata only")):
            ready = ml.dataset_readiness(self.config())
        self.assertTrue(ready["ready"], ready["errors"])
        self.assertEqual(ready["split_source"], "campaign_plan")
        self.assertEqual(ready["dataset_plan_sha256"], self.plan["sha256"])
        mutations = [lambda p: p.update(extra="no"), lambda p: p.update(sha256="0" * 64),
                     lambda p: p.update(anchor_samples=True),
                     lambda p: p["recordings"][0].update(sample_starts=[0, 0]),
                     lambda p: p["recordings"][0].update(sample_starts=[True]),
                     lambda p: p["recordings"][0].update(recording_id="unknown"),
                     lambda p: p["recordings"][0].update(split="unknown")]
        for index, mutate in enumerate(mutations):
            plan = copy.deepcopy(self.plan)
            mutate(plan)
            with self.subTest(mutation=index), self.assertRaises(ValueError):
                ml.validate_experiment_config(self.config(dataset_plan=plan))
        with self.assertRaises(ValueError):
            ml.validate_experiment_config(self.config(use_all_recordings=True, evaluation_mode="training_only"))

    def test_frozen_sparse_positions_groups_and_anchor_are_shared_for_every_length(self):
        config = ml.validate_experiment_config(self.config())
        planned = ml._planned_split_groups(config)
        original_read, reads = sigmf.read_recording, []
        def read(path, start=0, count=None):
            reads.append((str(path), start, count))
            return original_read(path, start=start, count=count)
        with mock.patch.object(sigmf, "read_recording", side_effect=read):
            small = ml._recording_groups(config, 256, include_test=False, anchor_length=1024)
            large = ml._recording_groups(config, 512, include_test=False, anchor_length=1024)
        test_paths = {self.entries[2]["metadata_path"], self.entries[5]["metadata_path"]}
        self.assertTrue(all(path not in test_paths for path, _, _ in reads))
        self.assertEqual({start for _, start, _ in reads}, {0, 1024})
        for split in ("train", "validation"):
            self.assertEqual(sorted({row["group_id"] for row in small[split]}), planned[split])
            for first, second in zip(small[split], large[split]):
                np.testing.assert_array_equal(first["iq"], second["iq"][:256])
                self.assertEqual(first["source_window_samples"], 1024)
                self.assertEqual(first["sample_start"], second["sample_start"])
        self.assertEqual(small["test"], [])
        with self.assertRaises(ValueError):
            ml._recording_groups(config, 2048, include_test=False)

    def test_local_origin_alias_and_session_conflicts_cannot_be_overridden_by_global_ids(self):
        self.mutate(self.entries[2], lambda glob: glob.update({"sc:origin_recording_id": "origin-AM-0"}))
        ready = ml.dataset_readiness(self.config())
        self.assertFalse(ready["ready"])
        self.assertTrue(any("Payloadursprünge" in error for error in ready["errors"]))
        self.mutate(self.entries[2], lambda glob: glob.update({"sc:origin_recording_id": "origin-AM-2"}))
        for entry in self.entries:
            self.mutate(entry, lambda glob: glob.update({"sc:session_id": "one-session"}))
        ready = ml.dataset_readiness(self.config())
        self.assertFalse(ready["ready"])
        self.assertTrue(any("Aufnahmesitzung" in error for error in ready["errors"]))
        consent = ml.dataset_readiness(self.config(allow_same_session=True))
        self.assertTrue(consent["ready"], consent["errors"])
        self.assertFalse(consent["validation_independence"]["session_independent"])

    def test_class_coverage_short_windows_and_changed_numeric_reads_fail_closed(self):
        plan = copy.deepcopy(self.plan)
        plan["recordings"][2]["split"] = "train"
        self.assertFalse(ml.dataset_readiness(self.config(dataset_plan=seal(plan)))["ready"])
        plan = copy.deepcopy(self.plan)
        plan["recordings"][0]["sample_starts"] = [2000]
        self.assertFalse(ml.dataset_readiness(self.config(dataset_plan=seal(plan)))["ready"])
        config = ml.validate_experiment_config(self.config())
        with mock.patch.object(sigmf, "read_recording", return_value=(np.ones(100, np.complex64), {})):
            with self.assertRaisesRegex(ValueError, "verkürzt"):
                ml._recording_groups(config, 512, include_test=False)

    def test_baseline_candidate_never_accesses_numeric_test_and_preserves_execution_context(self):
        original_read = sigmf.read_recording
        test_paths = {self.entries[2]["metadata_path"], self.entries[5]["metadata_path"]}
        def read(path, **kwargs):
            self.assertNotIn(str(path), test_paths)
            return original_read(path, **kwargs)
        observed = []
        context = {"resolved_cpu_threads": 2, "resolved_preprocessing_workers": 1,
                   "nested_parallelism_disabled": True, "process_isolated": True}
        with mock.patch.object(sigmf, "read_recording", side_effect=read):
            report = ml.run_campaign_candidate(self.config(), self.root / "candidate", lambda _: observed.append(ml._worker_settings()), _execution_context=context)
        self.assertEqual(report["evaluation_scope"], "validation_only")
        self.assertFalse(report["test_evaluation_available"])
        self.assertEqual(report["final_test_evaluations"], 0)
        self.assertIsNone(report["metrics"]["accuracy"])
        self.assertGreater(report["validation"]["count"], 0)
        self.assertEqual(report["trials"], [])
        self.assertEqual(report["dataset_plan"], self.plan)
        self.assertEqual(report["config"]["dataset_plan"], self.plan)
        self.assertTrue(all(value["nested_parallelism_disabled"] for value in observed))
        self.assertIsNone(ml._EXECUTION_CONTEXT.get())
        manifest = ml.load_model_metadata(report["model_path"])
        self.assertEqual(manifest["dataset_plan_sha256"], self.plan["sha256"])
        self.assertFalse(manifest["test_evaluation_available"])

    def test_hpo_candidate_defers_test_and_retains_all_completed_trials(self):
        config = self.config(optimization={"enabled": True, "max_trials": 2, "timeout_seconds": 1,
                        "search_space": {"segment_lengths": [256, 512], "batch_sizes": [4], "epochs": [1]}})
        original_read = sigmf.read_recording
        test_paths = {self.entries[2]["metadata_path"], self.entries[5]["metadata_path"]}
        def read(path, **kwargs):
            self.assertNotIn(str(path), test_paths)
            return original_read(path, **kwargs)
        with mock.patch.object(ml, "execute_jobs", side_effect=inline_execution), \
             mock.patch.object(sigmf, "read_recording", side_effect=read):
            report = ml.run_campaign_candidate(config, self.root / "hpo")
        self.assertEqual(report["optimization"]["timeout_seconds"], 0)
        self.assertEqual(report["optimization"]["completed_trials"], 2)
        self.assertEqual(report["optimization"]["test_evaluations"], 0)
        self.assertEqual(report["optimization"]["final_test_status"], "deferred")
        self.assertEqual(report["reference_window_samples"], 1024)
        self.assertIsNone(report["metrics"]["accuracy"])
        for trial in report["optimization"]["trials"]:
            self.assertEqual(trial["report"]["split_groups"], report["split_groups"])
            self.assertEqual(trial["report"]["evaluation_scope"], "validation_only")
            self.assertEqual(trial["report"]["final_test_evaluations"], 0)
        finished = ml.finalize_campaign_candidate(report, config)
        self.assertEqual(finished["optimization"]["test_evaluations"], 1)
        self.assertEqual(finished["optimization"]["best_trial"], report["optimization"]["best_trial"])
        self.assertEqual(finished["score"], report["score"])
        self.assertEqual(finished["final_test_evaluations"], 1)

    def test_final_test_uses_locked_model_only_once_and_never_reranks(self):
        report = ml.run_campaign_candidate(self.config(), self.root / "final")
        original_read, reads = sigmf.read_recording, []
        test_paths = {self.entries[2]["metadata_path"], self.entries[5]["metadata_path"]}
        def read(path, **kwargs):
            self.assertIn(str(path), test_paths)
            reads.append(str(path))
            return original_read(path, **kwargs)
        with mock.patch.object(sigmf, "read_recording", side_effect=read):
            finished = ml.finalize_campaign_candidate(report, self.config())
        self.assertEqual(len(reads), 4)
        self.assertEqual(finished["final_test_evaluations"], 1)
        self.assertTrue(finished["test_evaluation_available"])
        self.assertIsInstance(finished["metrics"]["accuracy"], float)
        for key in ("score", "validation", "selected_candidate", "selection", "split_groups"):
            self.assertEqual(finished[key], report[key])
        with mock.patch.object(sigmf, "read_recording", side_effect=AssertionError("no second test")):
            self.assertEqual(ml.finalize_campaign_candidate(finished, self.config()), finished)
            self.assertEqual(ml.finalize_campaign_candidate(report, self.config()), finished)

    def test_finalizer_rejects_changed_plan_model_and_evaluation_grid_before_test_reads(self):
        report = ml.run_campaign_candidate(self.config(), self.root / "locked")
        changed = copy.deepcopy(self.plan)
        changed["recordings"][0]["sample_starts"] = [1, 1024]
        with mock.patch.object(sigmf, "read_recording", side_effect=AssertionError("no test access")):
            with self.assertRaisesRegex(ValueError, "Datenplan|Auswertungsbedingungen"):
                ml.finalize_campaign_candidate(report, self.config(dataset_plan=seal(changed)))
            with self.assertRaisesRegex(ValueError, "Auswertungsbedingungen"):
                ml.finalize_campaign_candidate(report, self.config(snr_db=[30]))
            with (Path(report["model_path"]) / "weights.npz").open("ab") as stream:
                stream.write(b"changed")
            with self.assertRaisesRegex(ValueError, "Modell wurde verändert"):
                ml.finalize_campaign_candidate(report, self.config())

    def test_planner_to_real_isolated_campaign_runner_and_finalizer(self):
        from signalclassifier.campaign_planning import build_campaign_plan
        from signalclassifier.campaign_worker import campaign_job_runner
        from signalclassifier.execution import execute_jobs
        plan = build_campaign_plan(self.entries, [{"id": "feature-lda"}],
                                   {"allow_same_session": False, "segment_lengths": [256, 512, 1024], "torch_available": False})
        self.assertTrue(plan["ready"], plan["exclusions"])
        config = copy.deepcopy(plan["profiles"][0]["config"])
        topology = config["topologies"][0]
        config.update(topology=topology, topology_id=topology["id"], device="cpu",
                      execution={"mode": "serial", "max_workers": 1})
        output = self.root / "isolated-candidate"
        result = execute_jobs([{"id": "baseline", "config": config, "output_dir": str(output),
                               "kwargs": {"job_signature": "baseline-signature"}}], config,
                              _runner=campaign_job_runner)
        self.assertEqual(result["outcomes"][0]["status"], "completed", result["outcomes"])
        candidate = result["outcomes"][0]["report"]
        self.assertEqual(candidate["evaluation_scope"], "validation_only")
        self.assertEqual(candidate["final_test_evaluations"], 0)
        self.assertTrue(candidate["execution_worker"]["process_isolated"])
        finalized = execute_jobs([{"id": "final", "config": config, "output_dir": str(self.root / "isolated-final"),
                                  "kwargs": {"phase": "final_test", "report_path": str(output / "campaign-result.json"),
                                             "job_signature": "final-signature"}}], config,
                                 _runner=campaign_job_runner)
        self.assertEqual(finalized["outcomes"][0]["status"], "completed", finalized["outcomes"])
        report = finalized["outcomes"][0]["report"]
        self.assertEqual(report["final_test_evaluations"], 1)
        self.assertEqual(report["score"], candidate["score"])
        self.assertEqual(report["dataset_plan_sha256"], config["dataset_plan"]["sha256"])


if __name__ == "__main__":
    unittest.main()
