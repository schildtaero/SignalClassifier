"""Campaign paper exports stay public, profile-local, and offline in tests."""
import copy
import hashlib
import json
import os
import unittest
from unittest import mock

from signalclassifier import campaign_publication as campaign_pub
from signalclassifier import publication
from tests.test_publication import FakeGitHub, TOKEN, fixture


SECRET = "PRIVATE_CAMPAIGN_CANARY_7a5d21"


def example():
    experiment, inventory, events = fixture()
    experiment = copy.deepcopy(experiment)
    experiment["id"] = "run-" + SECRET
    experiment["profile_id"] = "profile-" + SECRET
    experiment["phase"] = "optimization"
    experiment["dataset_inventory"] = inventory
    experiment["events"] = events
    experiment["report"]["score"] = {"total": 70, "quality_score_available": True}
    experiment["report"]["dataset_plan"] = {"sha256": "9" * 64, "anchor_samples": 1024,
        "recordings": [{"recording_id": SECRET, "path": "/private/" + SECRET, "sample_starts": [0, 1024]}]}
    experiment["report"]["dataset_plan_sha256"] = "9" * 64
    campaign = {"id": "campaign-" + SECRET, "status": "completed", "created_at": "2026-12-01T10:00:00+00:00",
        "finished_at": "2026-12-01T11:00:00+00:00", "name": SECRET,
        "config": {"seed": 42, "selection_objective": "score", "overall_timeout_seconds": 9999,
                   "notes": SECRET, "uri": SECRET, "token": TOKEN},
        "plan": {"counts": {"input_recordings": 6, "profiles": 1, "private": SECRET},
                 "profiles": [{"id": experiment["profile_id"], "classes": ["AM", "FM"],
                     "comparison_group_id": SECRET, "name": SECRET,
                     "recording_ids": [SECRET], "selected_topology_ids": ["feature-lda"],
                     "dataset_plan": experiment["report"]["dataset_plan"]}],
                 "exclusions": [{"recording_id": SECRET, "reason_code": "sample_gaps", "message": SECRET,
                                 "label": SECRET, "uri": SECRET, "count": 1}],
                 "algorithm_steps": [{"phase": "optimization", "status": "completed", "trial_count": 30, "message": SECRET}]},
        "results": [], "failures": [{"job_id": SECRET, "profile_id": experiment["profile_id"],
            "topology_id": "feature-lda", "reason_code": "step_timeout", "phase": "optimization",
            "duration_seconds": 100, "error": SECRET, "report_path": "/private/" + SECRET}],
        "provenance": experiment["provenance"], "rankings_by_profile": {}, "raw_logs": [SECRET]}
    return campaign, [experiment]


def decode(files):
    top = json.loads(files["campaign.json"])
    profiles = [json.loads(files[row["json"]]) for row in top["profiles"]]
    return top, profiles


def job(profile, topology="feature-lda", phase="baseline", score=70, validation=.8, test=.5, **changes):
    return {"job_id": "job-" + SECRET + str(score), "profile_id": profile, "topology_id": topology,
        "phase": phase, "trial": 1, "status": "completed", "duration_seconds": 5,
        "config": {"source": "recordings", "evaluation_mode": "independent", "classes": ["AM", "FM"],
                   "epochs": 2, "private": SECRET, "recordings": [{"path": SECRET}]},
        "validation": {"macro_f1": validation, "balanced_accuracy": validation, "notes": SECRET},
        "metrics": {"macro_f1": test, "training_seconds": 4, "latency_ms_p95": .8, "model_bytes": 512, "path": SECRET},
        "score": {"total": score, "quality_score_available": True, "private": SECRET}, "report_path": "/private/" + SECRET, **changes}


class CampaignPublicationTests(unittest.TestCase):
    def test_existing_typed_projection_preserves_methods_curves_groups_and_hashes(self):
        campaign, experiments = example()
        files = campaign_pub.make_campaign_package(campaign, experiments)
        top, profiles = decode(files)
        self.assertEqual(len(profiles), 1)
        run = profiles[0]["experiments"][0]
        model = run["experiment"]["models"][0]
        self.assertEqual(model["validation"]["macro_f1"], .8)
        self.assertEqual(model["test"]["macro_f1"], .8)
        self.assertEqual(len(model["optimization"]["trials"]), 2)
        self.assertEqual(model["history"][0]["training_loss"], .4)
        self.assertEqual(model["split_groups"]["train"][0], run["dataset"]["recordings"][0]["group_alias"])
        self.assertEqual(run["dataset_plan_sha256"], "9" * 64)
        self.assertEqual(run["dataset_plan"]["anchor_samples"], 1024)
        self.assertEqual(top["counts"]["input_recordings"], 6)
        self.assertFalse(top["global_ranking_available"])
        self.assertNotIn("overall_timeout_seconds", top["config"])
        self.assertEqual(top["failures"][0]["reason_code"], "step_timeout")
        self.assertEqual(files, campaign_pub.make_campaign_package(campaign, experiments))
        manifest = json.loads(files["manifest.json"])
        for name, row in manifest["files"].items():
            self.assertEqual(row, {"bytes": len(files[name]), "sha256": hashlib.sha256(files[name]).hexdigest()})

    def test_private_known_and_unknown_containers_never_pass_through(self):
        campaign, experiments = example()
        campaign["results"] = [job(experiments[0]["profile_id"])]
        files = campaign_pub.make_campaign_package(campaign, experiments)
        joined = b"".join(files.values()).decode()
        for canary in (SECRET, TOKEN, "/private/", "report_path", '"raw_logs":', "recording_ids"):
            self.assertNotIn(canary, joined)
        top, profiles = decode(files)
        self.assertEqual(profiles[0]["jobs"][0]["phase"], "baseline")
        self.assertEqual(profiles[0]["jobs"][0]["config"]["epochs"], 2)
        self.assertNotIn("private", profiles[0]["jobs"][0]["config"])
        campaign["plan"]["exclusions"][0]["reason_code"] = SECRET
        campaign["plan"]["counts"]["input_recordings"] = {"path": SECRET}
        campaign["results"][0]["validation"]["macro_f1"] = {"iq": SECRET}
        campaign["results"][0]["score"]["total"] = {"path": SECRET}
        files = campaign_pub.make_campaign_package(campaign, experiments)
        self.assertNotIn(SECRET, b"".join(files.values()).decode())
        self.assertEqual(json.loads(files["campaign.json"])["exclusions"][0]["reason_code"], "unknown")

    def test_small_job_rows_keep_best_hpo_trial_and_final_test_cannot_change_rank(self):
        campaign, experiments = example(); profile = experiments[0]["profile_id"]
        campaign["results"] = [job(profile, score=70), job(profile, phase="optimization", score=80),
            job(profile, phase="optimization", score=50),
            job(profile, topology="feature-mlp-16", phase="optimization", score=90),
            job(profile, phase="final_test", score=999, test=1),
            job(profile, topology="feature-mlp-16", phase="final_test", score=0, test=.1)]
        campaign["rankings_by_profile"] = {profile: ["feature-lda", "feature-mlp-16"]}
        top, profiles = decode(campaign_pub.make_campaign_package(campaign, []))
        ranking = profiles[0]["ranking"]
        self.assertEqual([row["model_id"] for row in ranking], ["feature-mlp-16", "feature-lda"])
        self.assertEqual([row["validation_score"] for row in ranking], [90, 80])
        self.assertEqual([row["final_test_macro_f1"] for row in ranking], [.1, 1])
        self.assertEqual(top["results"][-1]["score"], None)
        self.assertEqual(top["results"][0]["test"], None)
        self.assertIn(b"validation_only", next(value for name, value in campaign_pub.make_campaign_package(campaign, []).items() if name.endswith('.csv')))

    def test_profiles_with_different_classes_never_share_ranking(self):
        campaign, experiments = example(); first = experiments[0]["profile_id"]
        second = "another-private-profile"
        campaign["plan"]["profiles"].append({"id": second, "classes": ["AM", "POCSAG"]})
        row = job(second, topology="feature-mlp-16", score=95)
        row["config"]["classes"] = ["AM", "POCSAG"]
        campaign["results"] = [job(first, score=60), row]
        top, profiles = decode(campaign_pub.make_campaign_package(campaign, []))
        self.assertFalse(top["global_ranking_available"])
        self.assertEqual([len(profile["ranking"]) for profile in profiles], [1, 1])
        self.assertEqual(profiles[0]["ranking"][0]["validation_score"], 60)
        self.assertEqual(profiles[1]["ranking"][0]["validation_score"], 95)

    def test_worker_finish_profiles_shape_and_reason_codes_are_preserved(self):
        campaign, experiments = example()
        profile = experiments[0]["profile_id"]
        experiments[0].pop("phase")
        campaign["profile_experiments"] = experiments
        campaign["status"] = "completed_with_warnings"
        campaign["optimization_selection"] = {profile: ["feature-lda"]}
        campaign["model_results"] = [job(profile, phase="final_test")]
        campaign["config"].update(optimization_top_k=10, optimization_trials=30, epochs=8,
                                  segment_lengths=[512, 1024], device="cpu")
        campaign["plan"]["profiles"][0].update(label_axis="modulation", label_source="recording_annotations",
            split_source="library_origin_assignment", topology_ids=["feature-lda"], segment_lengths=[512, 1024],
            quota={"segments_by_split": {"train": 20, "validation": 10, "test": 10}, "capped": True,
                   "all_selected_recordings_represented": True, "selected_segments": 40, "uri": SECRET})
        codes = ["job_failed", "step_timeout", "worker_exit", "cancelled", "missing_source", "source_changed",
                 "no_evaluable_profiles", "publication_failed", "planning_failed", "interrupted"]
        campaign["failures"] = [{"reason_code": code, "phase": "inventory", "error": SECRET} for code in codes]
        campaign["provenance"]["software"]["source_files_sha256"]["campaign_worker.py"] = "8" * 64
        campaign["provenance"]["software"]["source_fingerprint_sha256"] = "7" * 64
        top, profiles = decode(campaign_pub.make_campaign_package(campaign))
        self.assertEqual(top["status"], "completed_with_warnings")
        self.assertEqual(top["config"]["optimization_trials"], 30)
        self.assertEqual([row["reason_code"] for row in top["failures"]], codes)
        self.assertEqual(profiles[0]["experiments"][0]["phase"], "final_test")
        self.assertEqual(profiles[0]["top10_search_plan"], ["feature-lda"])
        self.assertEqual(profiles[0]["finalized_model_ids"], ["feature-lda"])
        self.assertEqual(profiles[0]["quota"]["segments_by_split"]["test"], 10)
        self.assertEqual(top["software"]["source_files_sha256"]["campaign_worker.py"], "8" * 64)
        self.assertEqual(top["source_fingerprint_sha256"], "7" * 64)

    def test_baseline_can_beat_hpo_and_tie_breaks_match_worker(self):
        campaign, experiments = example(); profile = experiments[0]["profile_id"]
        baseline = job(profile, score=95)
        smaller = job(profile, topology="feature-mlp-16", score=95)
        smaller["metrics"]["model_bytes"] = 256
        campaign["results"] = [baseline, job(profile, phase="optimization", score=80), smaller]
        _, profiles = decode(campaign_pub.make_campaign_package(campaign, []))
        self.assertEqual([row["model_id"] for row in profiles[0]["ranking"]], ["feature-mlp-16", "feature-lda"])
        self.assertEqual(profiles[0]["ranking"][1]["validation_score"], 95)
        baseline["score"]["quality_score_available"] = False
        campaign["results"] = [baseline]
        _, profiles = decode(campaign_pub.make_campaign_package(campaign, []))
        self.assertEqual(profiles[0]["ranking"], [])

    def test_macro_f1_objective_does_not_require_a_quality_score_object(self):
        campaign, experiments = example()
        campaign["config"]["selection_objective"] = "macro_f1"
        experiments[0]["report"]["score"] = None
        _, profiles = decode(campaign_pub.make_campaign_package(campaign, experiments))
        self.assertEqual(profiles[0]["ranking"][0]["validation_macro_f1"], .8)
        self.assertIsNone(profiles[0]["ranking"][0]["validation_score"])

    def test_wrong_profile_classes_and_training_only_scores_are_not_ranked(self):
        campaign, experiments = example(); profile = experiments[0]["profile_id"]
        wrong = job(profile, score=100); wrong["config"]["classes"] = ["AM", "POCSAG"]
        train = job(profile, score=99); train["config"]["evaluation_mode"] = "training_only"
        campaign["results"] = [wrong, train]
        top, profiles = decode(campaign_pub.make_campaign_package(campaign, []))
        self.assertEqual(top["omitted_counts"]["class_mismatches"], 1)
        self.assertEqual(profiles[0]["ranking"], [])
        self.assertIsNone(profiles[0]["jobs"][0]["validation"])
        self.assertIsNone(profiles[0]["jobs"][0]["score"])

    def test_partial_failed_campaign_has_typed_failure_and_no_fabricated_quality(self):
        campaign, experiments = example(); campaign["status"] = "failed"
        campaign["results"] = [job(experiments[0]["profile_id"], status="timed_out")]
        top, profiles = decode(campaign_pub.make_campaign_package(campaign, []))
        self.assertEqual(top["status"], "failed")
        self.assertEqual(profiles[0]["ranking"], [])
        self.assertIsNone(profiles[0]["jobs"][0]["validation"])
        self.assertEqual(top["failures"][0]["duration_seconds"], 100)
        self.assertNotIn("error", top["failures"][0])

    def test_closed_paths_manifest_and_explicit_size_bounds(self):
        files = campaign_pub.make_campaign_package(*example())
        for path in ("../escape", "/absolute", "profiles/private.json", "model.pt", "iq.sigmf-data"):
            with self.subTest(path=path), self.assertRaises(publication.PublicationError):
                campaign_pub._check_package({**files, path: b"data"})
        changed = dict(files); changed["campaign.json"] += b" "
        with self.assertRaises(publication.PublicationError):
            campaign_pub._check_package(changed)
        with mock.patch.object(campaign_pub, "MAX_PACKAGE_BYTES", 100), self.assertRaises(publication.PublicationError):
            campaign_pub.make_campaign_package(*example())
        campaign, experiments = example()
        campaign["plan"]["profiles"].append({"id": "extra", "classes": ["AM", "FM"]})
        with mock.patch.object(campaign_pub, "MAX_PROFILES", 1):
            top, profiles = decode(campaign_pub.make_campaign_package(campaign, experiments))
        self.assertEqual(len(profiles), 1)
        self.assertEqual(top["omitted_counts"]["profiles"], 1)

    def test_publish_uses_separate_hashed_directory_no_force_and_existing_branch_protection(self):
        campaign, experiments = example(); files = campaign_pub.make_campaign_package(campaign, experiments)
        fake = FakeGitHub()
        with mock.patch.object(publication, "_GitHub", return_value=fake), mock.patch.object(publication, "_token", return_value=TOKEN):
            result = campaign_pub.publish_campaign({"enabled": True}, campaign["id"], files)
        self.assertTrue(result["directory"].startswith("paper-campaigns/"))
        self.assertNotIn(SECRET, result["directory"])
        self.assertEqual(result["file_count"], len(files))
        self.assertEqual(len(result["directory"].split("/")[1]), 32)
        for method, path, body in fake.calls:
            if method == "PATCH":
                self.assertIs(body["force"], False)
        with mock.patch.object(publication, "_GitHub") as api:
            self.assertEqual(campaign_pub.publish_campaign({"enabled": False}, campaign["id"], files), {"status": "disabled"})
            with self.assertRaises(publication.PublicationError):
                campaign_pub.publish_campaign({"enabled": True, "branch": "main"}, campaign["id"], files)
            api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
