"""Public campaign evidence assembled from the existing typed paper projector.

This module accepts no filesystem paths and never reads IQ or model files.
Only publish_campaign performs network work, after the closed package check.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import re

from . import publication as pub


MAX_PROFILES = 64
MAX_PROFILE_RUNS = 200
MAX_FILES = 256
MAX_FILE_BYTES = 8 * 1024**2
MAX_PACKAGE_BYTES = 64 * 1024**2
_KIND = "signalclassifier-campaign-paper-results"
_CAMPAIGN_STATUS = pub._STATUS | {"completed_with_warnings", "cancelling", "preparing", "resuming"}
_FILE = re.compile(r"(?:README\.md|campaign\.json|manifest\.json|profiles/profile-[a-f0-9]{24}\.(?:json|csv))\Z")
_PHASES = {"inventory", "planning", "baseline", "screening", "preliminary", "search", "optimization", "top10", "registration",
           "final", "final_test", "evaluation", "reporting", "publication", "completed", "queued", "unknown"}
_REASONS = {"unknown", "timeout", "timed_out", "cancelled", "interrupted", "out_of_memory", "numerical_error",
            "worker_error", "experiment_failed", "all_trials_failed", "no_validated_candidates", "no_completed_trials",
            "unverified_label", "missing_label", "unlabeled", "unverified", "no_verified_label", "single_class",
            "insufficient_groups", "insufficient_independent_groups", "insufficient_class_groups", "insufficient_segments",
            "not_enough_independent_groups", "class_limit", "too_many_classes", "dataset_budget", "integrity_error",
            "incomplete_capture", "sample_gaps", "missing_recording", "recording_missing", "read_error", "metadata_invalid",
            "unreadable_metadata", "invalid_config", "invalid_dataset", "unsupported", "profile_class_mismatch",
            "duplicate_topology", "family_unavailable", "generator_split_conflict", "incomplete_class_split",
            "insufficient_comparable_classes", "invalid_generator_provenance", "invalid_label", "invalid_label_axis",
            "invalid_recording_id", "invalid_topology", "no_available_topology", "no_complete_group_split",
            "no_complete_length_profile", "recording_too_short", "shorter_than_profile_anchor", "topology_incompatible",
            "topology_unavailable", "torch_unavailable", "unconfirmed_label", "unreadable_recording",
            "watchdog_timeout", "step_timeout", "stalled", "preprocessing_failed", "job_failed", "worker_exit",
            "missing_source", "source_changed", "no_evaluable_profiles", "publication_failed", "planning_failed"}
_COUNTS = {"recordings", "selected_recordings", "eligible_recordings", "excluded_recordings", "verified_recordings",
           "groups", "classes", "profiles", "jobs", "planned_jobs", "completed_jobs", "failed_jobs", "timed_out_jobs",
           "segments", "train_segments", "validation_segments", "test_segments", "models", "topologies", "trials",
           "input_recordings", "inventoried_recordings", "confirmed_recordings", "planned_recordings",
           "input_topologies", "available_topologies", "planned_topologies", "candidate_experiments", "global_origin_groups"}
_CONFIG_NUMBERS = {"seed", "segment_length", "samples_per_class", "screening_epochs", "screening_trials",
                   "search_trials", "search_epochs", "max_trials", "top_k", "top10_count", "final_epochs",
                   "trial_timeout_seconds", "job_timeout_seconds", "max_workers", "cpu_threads", "gpu_workers",
                   "epochs", "optimization_top_k", "optimization_trials"}


def _encoded(value):
    return pub._encoded(value)


def _id(value):
    return value if isinstance(value, str) and 0 < len(value) <= 4096 else None


def _bucket(identifier):
    if _id(identifier) is None:
        raise pub.PublicationError("invalid_package")
    return hashlib.sha256(("signalclassifier-campaign-v1\0" + identifier).encode()).hexdigest()[:32]


def _counts(value):
    return {key: int(number) for key in sorted(_COUNTS)
            if type(number := pub._obj(value).get(key)) is int and 0 <= number <= 10**12}


def _date(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc).isoformat() if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _numbers(value, keys):
    return {key: number for key, number in pub._numbers(value, keys).items() if number >= 0}


def _classes(report, config):
    values = pub._arr(pub._obj(report).get("classes")) or pub._arr(pub._obj(config).get("classes"))
    return {item for item in values if isinstance(item, str)}


def _csv(profile_alias, runs, jobs):
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["profile_alias", "run_alias", "phase", "status", "model_id", "evaluation_scope",
                     "validation_score", "validation_macro_f1", "validation_balanced_accuracy",
                     "final_test_macro_f1", "final_test_balanced_accuracy", "training_seconds", "latency_ms_p95", "model_bytes"])
    for run in runs:
        for model in run["experiment"]["models"]:
            val, test = pub._obj(model.get("validation")), pub._obj(model.get("test"))
            resource = pub._obj(model.get("resource_metrics"))
            writer.writerow([profile_alias, run["run_alias"], run["phase"], run["status"], model["public_id"],
                model.get("evaluation_scope"), pub._obj(model.get("score")).get("total"), val.get("macro_f1"),
                val.get("balanced_accuracy"), test.get("macro_f1"), test.get("balanced_accuracy"),
                resource.get("training_seconds"), resource.get("latency_ms_p95"), resource.get("model_bytes")])
    for job in jobs:
        val, test, resource = pub._obj(job.get("validation")), pub._obj(job.get("test")), pub._obj(job.get("resource_metrics"))
        writer.writerow([profile_alias, job["job_alias"], job["phase"], job["status"], job["model_id"], job["evaluation_scope"],
            pub._obj(job.get("score")).get("total"), val.get("macro_f1"), val.get("balanced_accuracy"),
            test.get("macro_f1"), test.get("balanced_accuracy"), resource.get("training_seconds"),
            resource.get("latency_ms_p95"), resource.get("model_bytes")])
    return output.getvalue().encode("utf-8")


def _rankings(runs, jobs, objective="score"):
    # Match the worker's best validated baseline-or-search candidate and its
    # validation-BA/model-size tie break. Final-test metrics only attach below.
    models, final_tests = {}, {}

    def metric(model):
        return (pub._obj(model.get("score")).get("total") if objective == "score"
                else pub._obj(model.get("validation")).get(objective))

    def selection_key(model):
        return (metric(model), pub._num(pub._obj(model.get("validation")).get("balanced_accuracy")) or 0,
                -(pub._num(pub._obj(model.get("resource_metrics")).get("model_bytes")) or 0))

    def retain(identifier, model):
        value = pub._num(metric(model))
        if value is None or (objective == "score" and pub._obj(model.get("score")).get("quality_score_available") is not True):
            return
        if identifier not in models or selection_key(model) > selection_key(models[identifier]):
            models[identifier] = model
    for run in runs:
        if run["status"] != "completed":
            continue
        for model in run["experiment"]["models"]:
            retain(model["public_id"], model)
    for job in jobs:
        if job["status"] != "completed":
            continue
        if job.get("test") is not None:
            final_tests[job["model_id"]] = job["test"]
        if job.get("score") is not None or (objective != "score" and job.get("validation") is not None):
            retain(job["model_id"], job)
    order = sorted(models, key=lambda identifier: (*(-value for value in selection_key(models[identifier])), identifier))
    return [{"rank": index + 1, "model_id": identifier,
             "validation_score": pub._obj(models[identifier].get("score")).get("total"), "selection_objective": objective,
             "validation_macro_f1": pub._obj(models[identifier].get("validation")).get("macro_f1"),
             "final_test_macro_f1": pub._obj(final_tests.get(identifier, models[identifier].get("test"))).get("macro_f1")}
            for index, identifier in enumerate(order)]


def make_campaign_package(campaign, profile_experiments=None):
    """Return a deterministic public bundle; profile IDs and source IDs are aliases.

    profile_experiments entries may carry profile_id, phase, id, config, report,
    provenance, dataset_inventory and events. Standard reports in results are
    also retained; exact duplicate projected model payloads are stored once.
    """
    if not isinstance(campaign, dict):
        raise pub.PublicationError("invalid_package")
    bucket = _bucket(campaign.get("id"))
    projector = pub._Projection(bucket)
    config, plan = pub._obj(campaign.get("config")), pub._obj(campaign.get("plan"))
    profiles, items = {}, {}
    omissions = {"profiles": 0, "runs": 0, "results": 0, "failures": 0, "exclusions": 0, "class_mismatches": 0}

    def profile(identifier, source=None):
        if _id(identifier) is None:
            return None
        if identifier not in profiles:
            if len(profiles) >= MAX_PROFILES:
                omissions["profiles"] += 1
                return None
            profiles[identifier] = pub._obj(source)
            items[identifier] = []
        return identifier

    for entry in pub._arr(plan.get("profiles"))[:MAX_PROFILES]:
        entry = pub._obj(entry)
        profile(entry.get("id", entry.get("profile_id")), entry)
    omissions["profiles"] += max(0, len(pub._arr(plan.get("profiles"))) - MAX_PROFILES)
    if profile_experiments is None:
        profile_experiments = campaign.get("profile_experiments", [])
    for index, entry in enumerate(pub._arr(profile_experiments)[:4096]):
        entry = pub._obj(entry)
        identifier = profile(entry.get("profile_id") or entry.get("id"))
        if identifier is not None:
            phase = entry.get("phase")
            if phase is None and pub._obj(entry.get("report")).get("evaluation_scope") == "validation_and_test":
                phase = "final_test"
            items[identifier].append((entry, phase, entry.get("status", "completed"), entry.get("id") or str(index)))
    omissions["runs"] += max(0, len(pub._arr(profile_experiments)) - 4096)
    results = []
    for index, raw in enumerate(pub._arr(campaign.get("results"))[:4096]):
        row = pub._obj(raw); identifier = profile(row.get("profile_id"))
        if identifier is None:
            omissions["results"] += 1
            continue
        report = pub._obj(row.get("report"))
        status, phase = pub._enum(row.get("status"), pub._STATUS), pub._enum(row.get("phase"), _PHASES)
        row_config = pub._obj(row.get("config"))
        expected_classes = _classes(profiles[identifier], pub._obj(profiles[identifier]).get("config"))
        actual_classes = _classes(report, row_config)
        if expected_classes and actual_classes and expected_classes != actual_classes:
            omissions["class_mismatches"] += 1
            continue
        evaluated = status == "completed" and row_config.get("evaluation_mode") != "training_only" and row.get("validation_status") != "unvalidated"
        validation_available = evaluated and phase in {"baseline", "screening", "preliminary", "search", "optimization"}
        test_available = evaluated and phase in {"final", "final_test", "evaluation"}
        results.append({"profile_alias": projector.alias("profile", identifier),
            "job_alias": projector.alias("job", row.get("job_id")),
            "model_id": projector.model_id(row.get("topology_id")),
            "status": status, "phase": phase, "config": projector.config(row_config),
            "validation": projector.quality(row.get("validation"), validation_available),
            "test": projector.quality(row.get("metrics"), test_available),
            "score": projector.score(row.get("score"), validation_available),
            "resource_metrics": pub._numbers(row.get("metrics"), pub._RESOURCES),
            "evaluation_scope": "validation_only" if validation_available else "validation_and_test" if test_available else "unknown",
            **_numbers(row, {"trial"}),
            "dataset_plan_sha256": pub._digest(row.get("dataset_plan_sha256")),
            **_numbers(row, {"duration_seconds", "elapsed_seconds"})})
        if report:
            experiment = {"config": report.get("config", config), "report": report,
                          "provenance": row.get("provenance", campaign.get("provenance", {}))}
            items[identifier].append((experiment, row.get("phase"), row.get("status", "unknown"), row.get("job_id") or str(index)))
    omissions["results"] += max(0, len(pub._arr(campaign.get("results"))) - 4096)

    files, public_profiles = {}, []
    objective = pub._enum(config.get("selection_objective", "score"), {"score", "macro_f1", "balanced_accuracy"}, "score")
    for identifier, source in profiles.items():
        alias = projector.alias("profile", identifier)
        expected_classes = _classes(source, source.get("config"))
        runs, seen = [], set()
        for entry, phase, status, run_id in items[identifier][:MAX_PROFILE_RUNS]:
            report, local_config = pub._obj(entry.get("report")), pub._obj(entry.get("config"))
            actual_classes = _classes(report, local_config)
            if not expected_classes and actual_classes:
                expected_classes = actual_classes
            if expected_classes and actual_classes and actual_classes != expected_classes:
                omissions["class_mismatches"] += 1
                continue
            safe_input = {**entry, "id": bucket, "status": pub._enum(status, pub._STATUS)}
            bundle = pub.make_publication_package(safe_input, entry.get("dataset_inventory"), entry.get("events"))
            evidence = json.loads(bundle["experiment.json"])
            if expected_classes:
                expected_public = {projector.label(label) for label in expected_classes}
                models = evidence["models"]
                evidence["models"] = [model for model in models if set(model.get("classes", [])) == expected_public]
                omissions["class_mismatches"] += len(models) - len(evidence["models"])
            signature = hashlib.sha256(_encoded({"models": evidence["models"], "phase": pub._enum(phase, _PHASES)})).hexdigest()
            if signature in seen:
                continue
            seen.add(signature)
            runs.append({"run_alias": projector.alias("run", str(run_id)), "phase": pub._enum(phase, _PHASES),
                "status": pub._enum(status, pub._STATUS), "experiment": evidence,
                "dataset": json.loads(bundle["dataset.json"]), "events_summary": json.loads(bundle["events-summary.json"]),
                "dataset_plan_sha256": pub._digest(report.get("dataset_plan_sha256")),
                "dataset_plan": {**_numbers(report.get("dataset_plan"), {"anchor_samples"}),
                    "sha256": pub._digest(pub._obj(report.get("dataset_plan")).get("sha256"))}})
        omissions["runs"] += max(0, len(items[identifier]) - MAX_PROFILE_RUNS)
        jobs = [row for row in results if row["profile_alias"] == alias]
        ranking = _rankings(runs, jobs, objective)
        selected = pub._obj(campaign.get("optimization_selection")).get(identifier, source.get("selected_topology_ids"))
        quota = pub._obj(source.get("quota"))
        profile_data = {"schema_version": 1, "profile_alias": alias,
            "classes": [projector.label(label) for label in sorted(expected_classes)[:64]],
            "class_count": len(expected_classes), "counts": _counts(source.get("counts")),
            "comparison_group_alias": projector.alias("comparison-group", source.get("comparison_group_id")),
            "label_axis": pub._enum(source.get("label_axis"), {"scheme", "waveform_family", "modulation", "protocol", "service", "emitter"}),
            "label_source": pub._enum(source.get("label_source"), {"generator_reference", "human_annotation", "recording_annotations"}),
            "split_source": pub._enum(source.get("split_source"), {"generator_cohorts", "library_origin_assignment"}),
            "dataset_plan_sha256": pub._digest(pub._obj(source.get("dataset_plan")).get("sha256")),
            "topology_ids": [projector.model_id(value) for value in pub._arr(source.get("topology_ids"))[:50] if _id(value)],
            "segment_lengths": [number for value in pub._arr(source.get("segment_lengths"))[:8]
                                if (number := pub._num(value)) is not None and 0 < number <= 65536],
            "quota": {**_numbers(quota, {"train_validation_iq_bytes", "test_iq_bytes", "available_segments", "selected_segments"}),
                      **pub._bools(quota, ("capped", "all_selected_recordings_represented")),
                      "segments_by_split": _numbers(quota.get("segments_by_split"), {"train", "validation", "test"})},
            "experiments": runs, "jobs": jobs, "ranking": ranking, "ranking_scope": "this_profile_only",
            "ranking_source": "validation_only", "final_test_used_for_ranking": False,
            "top10_search_plan": [projector.model_id(value) for value in pub._arr(selected)[:10] if _id(value)],
            "finalized_model_ids": [projector.model_id(row.get("topology_id"))
                for raw in pub._arr(campaign.get("model_results"))[:4096] if (row := pub._obj(raw)).get("profile_id") == identifier
                and row.get("status") == "completed" and _id(row.get("topology_id"))],
            "omitted_runs": max(0, len(items[identifier]) - MAX_PROFILE_RUNS)}
        relative = "profiles/" + alias
        files[relative + ".json"] = _encoded(profile_data)
        files[relative + ".csv"] = _csv(alias, runs, jobs)
        public_profiles.append({"profile_alias": alias, "classes": profile_data["classes"],
            "class_count": profile_data["class_count"], "experiment_count": len(runs),
            "json": relative + ".json", "csv": relative + ".csv", "ranking_scope": "this_profile_only"})

    failures = []
    for row in pub._arr(campaign.get("failures"))[:4096]:
        row = pub._obj(row)
        failures.append({"job_alias": projector.alias("job", row.get("job_id")),
            "profile_alias": projector.alias("profile", row.get("profile_id")),
            "model_id": projector.model_id(row.get("topology_id")),
            "reason_code": pub._enum(row.get("reason_code"), _REASONS),
            "phase": pub._enum(row.get("phase"), _PHASES), **_numbers(row, {"duration_seconds", "elapsed_seconds"})})
    omissions["failures"] = max(0, len(pub._arr(campaign.get("failures"))) - 4096)
    exclusions = []
    for row in pub._arr(plan.get("exclusions"))[:4096]:
        row = pub._obj(row)
        exclusions.append({"reason_code": pub._enum(row.get("reason_code"), _REASONS),
            "recording_alias": projector.alias("recording", row.get("recording_id")),
            "profile_alias": projector.alias("profile", row.get("profile_id")),
            "label": projector.label(row["label"]) if isinstance(row.get("label"), str) else None,
            **_numbers(row, {"count", "recordings", "groups", "segments"})})
    omissions["exclusions"] = max(0, len(pub._arr(plan.get("exclusions"))) - 4096)
    algorithms = []
    for row in pub._arr(plan.get("algorithm_steps"))[:32]:
        row = {"phase": row} if isinstance(row, str) else pub._obj(row)
        algorithms.append({"phase": pub._enum(row.get("phase"), _PHASES),
                           "status": pub._enum(row.get("status"), pub._STATUS),
                           **_numbers(row, {"candidate_count", "selected_count", "trial_count", "duration_seconds"})})
    public = {"schema_version": 1, "package_kind": _KIND, "campaign_alias": projector.alias("campaign", campaign["id"]),
        "status": pub._enum(campaign.get("status"), _CAMPAIGN_STATUS), "created_at": _date(campaign.get("created_at")),
        "finished_at": _date(campaign.get("finished_at")), "counts": _counts(plan.get("counts")),
        "config": {**_numbers(config, _CONFIG_NUMBERS),
                   **pub._bools(config, ("use_priors", "allow_same_session", "respect_generation_splits")),
                   "device": pub._enum(config.get("device"), {"auto", "cpu", "cuda"}),
                   "segment_lengths": [number for value in pub._arr(config.get("segment_lengths"))[:8]
                                       if (number := pub._num(value)) is not None and 0 < number <= 65536],
                   "execution": pub._execution({"requested": config.get("execution")}),
                   "selection_objective": pub._enum(config.get("selection_objective", "score"), {"score", "macro_f1", "balanced_accuracy"})},
        "profiles": public_profiles, "results": results, "failures": failures, "exclusions": exclusions,
        "algorithm_steps": algorithms, "omitted_counts": omissions,
        "method": {"phase_order": ["inventory", "baseline", "optimization", "final_test", "publication"],
            "baseline_candidates": "available_topologies_within_each_frozen_profile",
            "search_selection": "top_k_baseline_validation_score",
            "final_candidate_selection": "best_baseline_or_optimization_validation_score_then_BA_then_smaller_model",
            "overall_time_limit_seconds": None, "final_test_selection_effect": "none"},
        "software": pub._software(pub._obj(campaign.get("provenance")).get("software")),
        "configuration_sha256": pub._digest(pub._obj(campaign.get("provenance")).get("configuration_sha256")),
        "inventory_sha256": pub._digest(pub._obj(campaign.get("provenance")).get("inventory_sha256")),
        "source_fingerprint_sha256": pub._digest(pub._obj(pub._obj(campaign.get("provenance")).get("software")).get("source_fingerprint_sha256")),
        "ranking_scope": "within_each_profile_only", "global_ranking_available": False,
        "interpretation": {"final_test_separate": True, "class_profiles_are_not_comparable_rankings": True,
                           "iq_included": False, "weights_included": False, "raw_logs_included": False}}
    files["campaign.json"] = _encoded(public)
    files["README.md"] = ("# SignalClassifier public campaign evidence\n\n"
        "Typed campaign metadata and the existing sanitized paper evidence for each class profile.\n"
        "Rankings compare models only within the same class profile and use validation; final test metrics are separate.\n"
        "No global ranking across profiles. Profile CSVs retain phase and evaluation scope.\n"
        "No IQ, model weights, raw logs, local paths, private free text or credentials.\n"
        "Aliases preserve relationships within this campaign; their private mapping is not published.\n"
        "Limits and omissions are explicit. This is not the full private report bundle.\n").encode()
    files["manifest.json"] = _encoded({"schema_version": 1, "package_kind": _KIND, "projection_version": 1,
        "contains_iq": False, "contains_weights": False,
        "files": {name: {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()} for name, content in sorted(files.items())}})
    _check_package(files)
    return files


def _check_package(files):
    if (not isinstance(files, dict) or not {"README.md", "campaign.json", "manifest.json"} <= set(files)
            or len(files) > MAX_FILES or any(not isinstance(name, str) or _FILE.fullmatch(name) is None for name in files)
            or any(not isinstance(content, bytes) for content in files.values())):
        raise pub.PublicationError("invalid_package")
    if any(len(content) > MAX_FILE_BYTES for content in files.values()) or sum(map(len, files.values())) > MAX_PACKAGE_BYTES:
        raise pub.PublicationError("package_too_large")
    try:
        manifest = json.loads(files["manifest.json"])
        if manifest.get("package_kind") != _KIND or set(manifest["files"]) != set(files) - {"manifest.json"}:
            raise pub.PublicationError("invalid_package")
        for name, description in manifest["files"].items():
            if description != {"bytes": len(files[name]), "sha256": hashlib.sha256(files[name]).hexdigest()}:
                raise pub.PublicationError("invalid_package")
        for content in files.values():
            content.decode("utf-8")
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        raise pub.PublicationError("invalid_package") from None
    for name in pub._TOKEN_ENV:
        token = pub.os.environ.get(name, "").strip()
        if len(token) >= 8 and any(token.encode() in content for content in files.values()):
            raise pub.PublicationError("unsafe_package")
    if any(re.search(rb"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})", content) for content in files.values()):
        raise pub.PublicationError("unsafe_package")


def publish_campaign(settings, campaign_id, files):
    settings = pub.normalize_publication(settings)
    if not settings["enabled"]:
        return {"status": "disabled"}
    identifier = _bucket(campaign_id)
    _check_package(files)
    return pub._publish_files(settings, identifier, files, directory_prefix="paper-campaigns")
