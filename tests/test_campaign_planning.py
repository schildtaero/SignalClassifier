"""Frozen campaign planning, with tiny files or metadata-only fake inventories."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from signalclassifier import campaign_planning as planning, ml, sigmf
from signalclassifier.sigmf import write_recording


class CampaignPlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.serial = 0

    def recording(self, label, *, samples=1024, session="same-session", generation=None,
                  verified=True, extra=None):
        self.serial += 1
        identifier = f"r{self.serial:04d}"
        data = np.random.default_rng(self.serial).normal(size=(samples, 2)).astype(np.float32).view(np.complex64).ravel()
        metadata = {"sc:recording_id": identifier, "signalclassifier:group_id": session,
                    **(extra or {})}
        if generation is not None:
            metadata["sc:generation"] = generation
        path = write_recording(self.root / identifier, data, 256000, 118e6, extra=metadata)
        return {"id": identifier, "metadata_path": str(path), "label": label,
                "verified": verified, "group_id": session}

    def manual(self, *, count=3, samples=1024, labels=("AM", "FM"), sessions=False):
        return [self.recording(label, samples=samples, session=f"session-{label}-{index}" if sessions else "same-session")
                for label in labels for index in range(count)]

    def generated(self, labels=("AM", "FM"), facet="modulation", fixed=False, samples=1024):
        return [self.recording(label, samples=samples, generation={
            "campaign_id": "campaign-a", "payload_root_id": f"payload-{label}-{'fixed' if fixed else split}",
            "planned_split": split, "label_facet": facet, "facets": {facet: label},
            "reference_kind": "controlled_generator_reference"})
            for label in labels for split in planning.SPLITS]

    def plan(self, recordings, topologies=None, **config):
        return planning.build_campaign_plan(recordings, topologies or [{"id": "feature-lda"}],
                                            {"torch_available": False, "segment_lengths": [256, 512, 1024], **config})

    def assert_complete(self, profile):
        plan = profile["dataset_plan"]
        labels = {row["id"]: row["label"] for row in profile["config"]["recordings"]}
        groups = {}
        for split in planning.SPLITS:
            self.assertEqual(set(profile["classes"]), {labels[row["recording_id"]] for row in plan["recordings"] if row["split"] == split})
        for row in plan["recordings"]:
            self.assertEqual(groups.setdefault(row["group_id"], row["split"]), row["split"])
            self.assertTrue(row["sample_starts"])
            self.assertEqual(row["sample_starts"], sorted(set(row["sample_starts"])))
            self.assertLessEqual(len(row["sample_starts"]), 64)
        payload = {key: value for key, value in plan.items() if key != "sha256"}
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        self.assertEqual(plan["sha256"], hashlib.sha256(encoded).hexdigest())
        self.assertEqual(profile["config"]["segment_lengths"], [plan["anchor_samples"]])
        self.assertFalse(profile["config"]["use_all_recordings"])
        self.assertEqual(profile["config"]["evaluation_mode"], "independent")
        self.assertLessEqual(len(plan["recordings"]), 1000)
        self.assertLessEqual(profile["quota"]["train_validation_iq_bytes"], 128 * 1024 * 1024)
        self.assertLessEqual(profile["quota"]["test_iq_bytes"], 128 * 1024 * 1024)
        self.assertTrue(all(count <= 4096 for count in profile["quota"]["segments_by_split"].values()))

    def test_default_recording_holdout_freezes_one_dataset_for_custom_and_registry_models(self):
        recordings = self.manual()
        topologies = [{"id": "feature-lda"}, {"id": "custom-lda", "family": "feature_lda"}]
        with patch.object(sigmf, "read_recording", side_effect=AssertionError("planner must not load numeric IQ")):
            first = self.plan(recordings, topologies)
            second = self.plan(list(reversed(recordings)), list(reversed(topologies)))
        self.assertTrue(first["ready"], first["exclusions"])
        self.assertEqual(first["profiles"], second["profiles"])
        profile = first["profiles"][0]
        self.assertEqual(profile["segment_lengths"], [256, 512, 1024])
        self.assertEqual(profile["topology_ids"], ["custom-lda", "feature-lda"])
        self.assertTrue(any("Sitzung" in warning for warning in profile["warnings"]))
        self.assert_complete(profile)
        normalized = ml.validate_experiment_config(profile["config"])
        self.assertTrue(ml.dataset_readiness(normalized)["ready"])
        self.assertIsNone(first["total_time_limit_seconds"])
        self.assertEqual(first["optimization_top_k"], 10)

    def test_strict_policy_retains_sessions_and_never_falls_back_to_unrated_training(self):
        rows = self.manual()
        strict = self.plan(rows, allow_same_session=False)
        self.assertFalse(strict["ready"])
        self.assertEqual(strict["counts"]["planned_recordings"], 0)
        self.assertIn("insufficient_independent_groups", strict["warning_counts"])
        independent = self.plan(self.manual(sessions=True), allow_same_session=False)
        self.assertTrue(independent["ready"], independent["exclusions"])
        self.assertTrue(ml.dataset_readiness(independent["profiles"][0]["config"])["ready"])

    def test_strict_policy_also_uses_actual_metadata_sessions(self):
        rows = self.manual()
        for index, row in enumerate(rows):
            row["group_id"] = f"caller-alias-{index}"
        strict = self.plan(rows, allow_same_session=False)
        self.assertFalse(strict["ready"])
        self.assertEqual(strict["counts"]["global_origin_groups"], 1)

    def test_global_union_includes_unconfirmed_bridge_before_semantic_filtering(self):
        rows = self.manual()
        bridge = self.recording("POCSAG", verified=False, extra={
            "sc:origin_recording_id": rows[0]["id"], "sc:parent_recording_id": rows[1]["id"]})
        result = self.plan(rows + [bridge])
        self.assertFalse(result["ready"])
        inventories = {row["recording_id"]: row for row in result["inventory"]}
        self.assertEqual(inventories[rows[0]["id"]]["effective_group_id"], inventories[rows[1]["id"]]["effective_group_id"])
        self.assertEqual(result["warning_counts"]["unconfirmed_label"], 1)
        self.assertTrue(any(row["recording_id"] == rows[0]["id"] and row["reason_code"] == "insufficient_independent_groups" for row in result["exclusions"]))

    def test_exact_duplicate_bytes_do_not_create_independent_sources(self):
        rows = self.manual()
        original = Path(rows[0]["metadata_path"]).with_suffix(".sigmf-data")
        Path(rows[1]["metadata_path"]).with_suffix(".sigmf-data").write_bytes(original.read_bytes())
        result = self.plan(rows)
        self.assertFalse(result["ready"])
        self.assertIn("insufficient_independent_groups", result["warning_counts"])

    def test_fixed_payloads_are_one_root_even_when_generator_split_option_is_false(self):
        result = self.plan(self.generated(fixed=True), respect_generation_splits=False)
        self.assertFalse(result["ready"])
        self.assertEqual(result["counts"]["global_origin_groups"], 2)
        self.assertEqual(result["warning_counts"]["insufficient_independent_groups"], 6)
        self.assertEqual(result["profiles"], [])

    def test_generator_axes_and_manual_labels_have_separate_profiles_and_declared_folds(self):
        generated = self.generated()
        protocol = self.generated(("POCSAG", "APRS"), "protocol")
        manual = self.manual()
        result = self.plan(generated + protocol + manual)
        self.assertEqual(len(result["profiles"]), 3, result["exclusions"])
        expected = {entry["id"]: entry for entry in generated + protocol}
        for profile in result["profiles"]:
            self.assert_complete(profile)
            if profile["label_source"] == "generator_reference":
                for row in profile["dataset_plan"]["recordings"]:
                    index = [entry["id"] for entry in generated + protocol].index(row["recording_id"]) % 3
                    self.assertEqual(row["split"], planning.SPLITS[index])
                self.assertTrue(ml.dataset_readiness(profile["config"])["ready"])
        self.assertEqual(len(expected), 12)

    def test_malformed_provenance_sample_gaps_and_unreadable_files_are_reported(self):
        rows = self.manual()
        bad = self.recording("AM", generation={"label_facet": "modulation"})
        gaps = self.recording("AM", extra={"sc:integrity": {"contains_sample_gaps": True}})
        missing = {"id": "missing", "metadata_path": str(self.root / "missing.sigmf-meta"), "label": "AM", "verified": True}
        result = self.plan(rows + [bad, gaps, missing])
        self.assertTrue(result["ready"])
        self.assertEqual(result["counts"]["excluded_recordings"], 3)
        for reason in ("invalid_generator_provenance", "sample_gaps", "unreadable_recording"):
            self.assertEqual(result["warning_counts"][reason], 1)

    def test_short_recordings_get_their_own_profile_without_shrinking_long_profile(self):
        long_rows = self.manual(samples=4096)
        short_rows = self.manual(samples=922)
        result = self.plan(long_rows + short_rows, segment_lengths=[512, 1024, 2048, 4096])
        anchors = {profile["dataset_plan"]["anchor_samples"] for profile in result["profiles"]}
        self.assertEqual(anchors, {512, 4096})
        self.assertEqual(result["counts"]["planned_recordings"], 12)
        for profile in result["profiles"]:
            self.assert_complete(profile)
            self.assertTrue(ml.dataset_readiness(profile["config"])["ready"])
            if profile["dataset_plan"]["anchor_samples"] == 4096:
                self.assertEqual(len(profile["exclusions"]), 6)

    def test_missing_torch_invalid_and_incompatible_topologies_have_explicit_reasons(self):
        topologies = [{"id": "feature-lda"}, {"id": "iq-cnn-16"}, {"id": "does-not-exist"},
                      {"id": "long-lda", "family": "feature_lda", "min_segment_length": 4096}]
        result = self.plan(self.manual(), topologies)
        self.assertEqual(result["profiles"][0]["topology_ids"], ["feature-lda"])
        for reason in ("torch_unavailable", "invalid_topology", "topology_incompatible"):
            self.assertIn(reason, result["warning_counts"])

    def fake_inventory(self, config, entries):
        self.assertTrue(config["allow_same_session"])
        self.assertTrue(config["respect_generation_splits"])
        return [{**entry, "metadata_path": "/not-read.sigmf-meta", "session_group_id": entry["group_id"],
                 "recording_group_id": entry.get("recording_group_id", entry["id"]), "recording_identifiers": (entry["id"],),
                 "parent_recording_ids": (), "sample_count": entry.get("sample_count", 65536),
                 "sample_rate": 256000, "integrity": None, "generation_present": False, "generation": None} for entry in entries]

    def test_large_library_is_fully_inventoried_and_bounded_in_stable_subprofiles(self):
        rows = [{"id": f"{label}-{index:04d}", "label": label, "verified": True, "group_id": f"session-{label}-{index}"}
                for label in ("AM", "FM") for index in range(510)]
        with patch.object(ml, "_config_recording_inventory", side_effect=self.fake_inventory):
            result = self.plan(rows, segment_lengths=[65536])
        self.assertTrue(result["ready"], result["exclusions"][:3])
        self.assertEqual(result["counts"]["input_recordings"], 1020)
        self.assertEqual(result["counts"]["planned_recordings"], 1020)
        self.assertEqual(result["counts"]["excluded_recordings"], 0)
        self.assertGreater(len(result["profiles"]), 1)
        self.assertTrue(any(row["reason_code"] == "recording_subprofiles" for row in result["warnings"]))
        for profile in result["profiles"]:
            self.assert_complete(profile)

    def test_more_than_64_classes_and_50_topologies_are_partitioned_without_omission(self):
        rows = [{"id": f"c{label}-{index}", "label": f"custom-{label:02d}", "verified": True,
                 "group_id": f"session-{label}-{index}"} for label in range(65) for index in range(3)]
        topologies = [{"id": f"lda-{index:02d}", "family": "feature_lda"} for index in range(51)]
        with patch.object(ml, "_config_recording_inventory", side_effect=self.fake_inventory):
            result = self.plan(rows, topologies, segment_lengths=[512])
        self.assertTrue(result["ready"], result["exclusions"][:3])
        self.assertEqual(result["counts"]["planned_recordings"], 195)
        self.assertEqual(result["counts"]["planned_topologies"], 51)
        self.assertEqual(len(result["profiles"]), 4)
        for profile in result["profiles"]:
            self.assertLessEqual(len(profile["classes"]), 64)
            self.assertLessEqual(len(profile["topology_ids"]), 50)
            self.assert_complete(profile)
        self.assertEqual(result["profiles"][0]["comparison_group_id"], result["profiles"][1]["comparison_group_id"])

    def test_input_objects_remain_unchanged_and_invalid_controls_fail_early(self):
        rows, topologies = self.manual(), [{"id": "feature-lda"}]
        before = copy.deepcopy((rows, topologies))
        self.plan(rows, topologies)
        self.assertEqual((rows, topologies), before)
        for changes in ({"allow_same_session": "yes"}, {"segment_lengths": [True]},
                        {"samples_per_class": 1}, {"torch_available": "yes"}):
            with self.assertRaises(ValueError):
                self.plan(rows, topologies, **changes)

    def test_three_groups_per_class_still_require_a_complete_actual_split(self):
        # Every three vertices of a four-vertex clique form a class. A three-
        # colour split cannot give every such class all three colours.
        rows = [{"id": f"class-{label}-group-{group}", "label": f"custom-{label}", "verified": True,
                 "group_id": f"session-{group}", "recording_group_id": f"root-{group}"}
                for label in range(4) for group in range(4) if group != label]
        with patch.object(ml, "_config_recording_inventory", side_effect=self.fake_inventory):
            result = self.plan(rows)
        self.assertFalse(result["ready"])
        self.assertEqual(result["counts"]["planned_recordings"], 0)
        self.assertEqual(result["warning_counts"]["no_complete_group_split"], 12)

    def test_eight_hpo_lengths_are_supported_while_baseline_has_one(self):
        lengths = [256, 512, 1024, 2048, 4096, 8192, 16384, 32768]
        result = self.plan(self.manual(samples=32768), segment_lengths=lengths)
        self.assertTrue(result["ready"])
        self.assertEqual(result["profiles"][0]["segment_lengths"], lengths)
        self.assertEqual(result["profiles"][0]["config"]["segment_lengths"], [32768])
        self.assert_complete(result["profiles"][0])

    def test_long_unicode_ids_respect_the_plan_metadata_budget(self):
        rows = [{"id": "🚀" * 300 + f"-{label}-{index}", "label": label, "verified": True,
                 "group_id": f"session-{label}-{index}", "sample_count": 16384}
                for label in ("AM", "FM") for index in range(200)]
        with patch.object(ml, "_config_recording_inventory", side_effect=self.fake_inventory):
            result = self.plan(rows, segment_lengths=[4096])
        self.assertTrue(result["ready"])
        self.assertEqual(result["counts"]["planned_recordings"], 400)
        for profile in result["profiles"]:
            payload = {key: value for key, value in profile["dataset_plan"].items() if key != "sha256"}
            self.assertLessEqual(len(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()), 524288)
            self.assert_complete(profile)

    def test_invalid_and_duplicate_ids_remain_excluded_in_complete_inventory(self):
        rows = self.manual()
        result = self.plan(rows + [copy.deepcopy(rows[0]), {"id": [], "verified": True}])
        self.assertTrue(result["ready"])
        self.assertEqual(result["counts"]["planned_recordings"], 6)
        self.assertEqual(result["counts"]["excluded_recordings"], 2)
        self.assertEqual([row["status"] for row in result["inventory"][-2:]], ["excluded", "excluded"])
        self.assertEqual([row["profile_ids"] for row in result["inventory"][-2:]], [[], []])


if __name__ == "__main__":
    unittest.main()
