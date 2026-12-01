"""Isolated campaign coordinator and bounded per-trial execution adapters."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import statistics
import time

from .campaigns import digest, now, read_json, write_json, compact_summary, status_index


class CampaignCancelled(RuntimeError):
    pass


def _file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _inventory(data_dir, progress):
    from .db import Store
    from .sigmf import recording_info
    root = Path(data_dir) / "recordings"
    annotations = {row["id"]: row for row in Store(Path(data_dir) / "library.sqlite3").all("label")}
    paths = sorted(root.glob("*.sigmf-meta"))
    recordings, fingerprints, exclusions = [], [], []
    for index, path in enumerate(paths):
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("unsafe source")
            info = recording_info(path)
            data = Path(info["data_path"])
            if data.is_symlink() or not data.resolve().is_relative_to(root.resolve()):
                raise ValueError("unsafe source")
            annotation = annotations.get(info["id"]) or {}
            glob = info["metadata"]["global"]
            label = annotation.get("label", glob.get("signalclassifier:label", ""))
            verified = annotation.get("verified", glob.get("signalclassifier:label_verified")) is True
            stat = data.stat()
            fingerprint = {"id": info["id"], "metadata_path": str(path), "data_path": str(data),
                "metadata_sha256": _file_hash(path), "data_sha256": _file_hash(data),
                "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "label": label, "verified": verified,
                "sample_rate": info["sample_rate"], "center_frequency_hz": info.get("center_frequency_hz"),
                "sample_count": info["sample_count"], "group_id": info.get("group_id"),
                "source": glob.get("sc:source", "recording"), "generation": glob.get("sc:generation")}
            if data.stat().st_size != stat.st_size or data.stat().st_mtime_ns != stat.st_mtime_ns:
                raise ValueError("source changed during inventory")
            fingerprints.append(fingerprint)
            recordings.append({"id": info["id"], "path": str(path), "metadata_path": str(path),
                               "label": label, "verified": verified, "group_id": info.get("group_id") or info["id"]})
        except (OSError, ValueError, UnicodeError, KeyError) as exc:
            exclusions.append({"recording_id": path.stem, "reason_code": "unreadable_recording",
                               "message": str(exc)})
        progress({"stage": "inventory", "progress": (index+1)/max(1, len(paths)),
                  "recordings_inspected": index+1, "recordings_total": len(paths)})
    return recordings, fingerprints, exclusions


def _register_model(data_dir, campaign_id, profile_id, topology_id, report):
    import shutil
    from . import ml
    from .db import Store
    data_dir = Path(data_dir)
    source = Path(report["model_path"]).resolve()
    if not source.is_relative_to((data_dir / "campaigns").resolve()):
        raise ValueError("Kampagnenmodell liegt außerhalb des privaten Laufverzeichnisses.")
    identifier = digest([campaign_id, profile_id, topology_id])[:32]
    destination = data_dir / "models" / identifier
    if not destination.exists():
        temporary = destination.with_name(destination.name+".pending")
        if temporary.exists():
            shutil.rmtree(temporary)
        shutil.copytree(source, temporary)
        os.replace(temporary, destination)
    if ml._campaign_artifacts_digest(destination) != ml._campaign_artifacts_digest(source):
        raise ValueError("Ein vorhandenes Kampagnenmodell wurde verändert; es wird nicht überschrieben.")
    metadata = ml.load_model_metadata(destination)
    Store(data_dir / "library.sqlite3").put("model", identifier, {**metadata,
        "name": f"Automatik · {topology_id}", "model_path": str(destination), "campaign_id": campaign_id,
        "profile_id": profile_id, "metrics": report["metrics"], "score": report["score"],
        "assessment_hardware": report.get("hardware"), "created_at": now()})
    return {"model_id": identifier, "metrics": report["metrics"], "score": report["score"], "validation": _validation(report)}


def _paper_artifacts(data_dir, identifier, campaign_path, config, progress):
    from .campaign_publication import make_campaign_package, publish_campaign
    from .publication import safe_error
    folder = Path(data_dir) / "campaigns" / identifier
    campaign = read_json(campaign_path)
    progress({"stage": "publication", "progress": 0., "message": "Paper-Paket vorbereiten"})
    files = make_campaign_package(campaign, campaign.get("profile_experiments", []))
    for index, (name, value) in enumerate(files.items()):
        path = folder / "paper" / name
        if not path.resolve().is_relative_to((folder / "paper").resolve()):
            raise ValueError("Ungültiger Veröffentlichungsdateiname")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        progress({"stage": "publication", "progress": .5*(index+1)/len(files)})
    write_json(folder / "paper-index.json", {"files": sorted(files)})
    result = {"status": "disabled"}
    if config["github_publication"]["enabled"]:
        progress({"stage": "publication", "progress": .5, "message": "GitHub-Veröffentlichung"})
        try:
            result = publish_campaign(config["github_publication"], identifier, files)
        except Exception as exc:
            result = {"status": "failed", "error": safe_error(exc), "finished_at": now()}
    progress({"stage": "publication", "progress": 1.})
    return {"publication": result, "local_paper_available": True}


def campaign_job_runner(config, output_dir, progress=None, *, phase="candidate", report_path=None,
                        request=None, data_dir=None, job_signature=None, campaign_id=None, profile_id=None,
                        campaign_path=None, _execution_context=None):
    """Runs inside existing isolated slots, with their CPU/GPU/timing gates."""
    from . import ml
    output = Path(output_dir)
    try:
        if phase == "planning":
            from .campaign_planning import build_campaign_plan
            from .experiment_log import software_provenance
            recordings, fingerprints, exclusions = _inventory(data_dir, progress)
            plan = build_campaign_plan(recordings, request["topologies"],
                                       {**request["config"], "torch_available": bool(importlib.util.find_spec("torch"))})
            plan.setdefault("exclusions", []).extend(exclusions)
            result = {"plan": plan, "fingerprints": fingerprints, "software": software_provenance(),
                      "hardware_at_queue": ml.hardware_profile()}
        elif phase == "publication":
            result = _paper_artifacts(data_dir, campaign_id, campaign_path, config, progress)
        elif phase == "registration":
            report = read_json(report_path)["report"]
            result = _register_model(data_dir, campaign_id, profile_id, config["topology_id"], report)
        elif phase == "final_test":
            candidate = read_json(report_path)["report"]
            result = ml.finalize_campaign_candidate(candidate, config, progress,
                                                    _execution_context=_execution_context)
        else:
            result = ml.run_campaign_candidate(config, output, progress,
                                               _execution_context=_execution_context)
        if job_signature:
            write_json(output / "campaign-result.json", {"job_signature": job_signature,
                                                        "report": result, "sha256": digest(result)})
        return result
    finally:
        ml.release_execution_job()


def _validation(report):
    selected = report.get("selected_candidate")
    for candidate in report.get("candidates", []):
        if candidate.get("candidate") == selected:
            return candidate.get("validation") or {}
    return report.get("validation") or {}


def _rank_key(row):
    score = row.get("score") or {}
    total = score.get("total")
    if not score.get("quality_score_available") or isinstance(total, bool) or not isinstance(total, (int, float)) or not math.isfinite(total):
        return None
    return total, (row.get("validation") or {}).get("balanced_accuracy", 0), -(row.get("metrics") or {}).get("model_bytes", 0)


class Coordinator:
    def __init__(self, data_dir, identifier):
        self.data_dir = Path(data_dir)
        self.identifier = identifier
        self.folder = self.data_dir / "campaigns" / identifier
        self.request = read_json(self.folder / "request.json")
        original = {key: value for key, value in self.request.items() if key != "sha256"}
        if digest(original) != self.request["sha256"]:
            raise ValueError("Kampagnenanforderung wurde verändert.")
        self.config = self.request["config"]
        self.summary = read_json(self.folder / "summary.json", 65536)
        self.campaign = read_json(self.folder / "campaign.json") if (self.folder / "campaign.json").is_file() else {
            "schema_version": 1, "id": identifier, "created_at": self.request["created_at"],
            "config": self.config, "results": [], "failures": [], "rankings_by_profile": {}, "profile_experiments": []}
        self.last_write = 0.
        self.ignore_cancel = False
        self.paper_written = False
        self.signatures = {}
        self.stage_jobs = []
        self.stage_done = 0
        self.future_jobs = None
        self.phase = "inventory"
        self.history = {}
        for row in self.campaign["results"]:
            if row.get("status") == "completed" and row.get("duration_seconds", 0) > 0:
                self.history.setdefault(row["phase"], []).append(row["duration_seconds"])
        self.other_summaries = []
        for path in self.folder.parent.glob("*/summary.json"):
            if path.parent != self.folder and not path.parent.is_symlink():
                try:
                    self.other_summaries.append(compact_summary(read_json(path, 65536)))
                except (OSError, ValueError):
                    pass
        self.other_summaries.sort(key=lambda row: row.get("created_at", ""), reverse=True)

    def emit(self, update=None, force=False):
        from .campaign_status import write_status_snapshot
        if not self.ignore_cancel and (self.folder / "cancel.json").is_file():
            raise CampaignCancelled("Kampagne abgebrochen")
        update = update or {}
        stamp = now()
        self.summary.update(status="running", phase=self.phase, controller_heartbeat_at=stamp)
        for key in (() if self.phase in {"inventory", "publication"} else ("topology_id", "trial", "epoch")):
            if key in update:
                self.summary[key] = update[key]
        execution = update.get("execution_progress") or {}
        if execution:
            self.summary["workers"] = execution.get("workers", [])[:8]
            self.summary["active_workers"] = execution.get("active_workers", 0)
        if update.get("stage") not in (None, "execution"):
            key = str(update.get("job_index", "coordinator"))
            signature = [update.get(name) for name in ("stage", "trial", "epoch", "progress", "recordings_inspected")]
            if self.signatures.get(key) != signature:
                self.signatures[key] = signature
                self.summary["last_progress_at"] = stamp
        values = self.history.get(self.phase, [])
        remaining = max(0, len(self.stage_jobs)-self.stage_done)
        if values and remaining:
            average = statistics.median(values)
            parallel = max(1, execution.get("active_workers", self.summary.get("active_workers", 1)))
            # State the scope honestly: future optimization/final-test costs
            # cannot be inferred reliably from a first model's runtime.
            self.summary["eta"] = {"available": True, "lower_seconds": average*.5*remaining/parallel,
                "upper_seconds": average*2.5*remaining/parallel,
                "basis": "Aktuelle Phase; gemessene Jobzeiten unter bisheriger Last. Spätere Phasen folgen separat."}
        else:
            self.summary["eta"] = {"available": False, "lower_seconds": None, "upper_seconds": None,
                                   "basis": "Für diese Phase noch keine vergleichbare Laufzeitmessung"}
        self.summary["phase_eta"] = self.summary["eta"]
        if self.future_jobs is not None:
            from .campaign_eta import estimate_remaining
            self.summary["eta"] = estimate_remaining([*self.stage_jobs, *self.future_jobs], self.campaign["results"],
                max(1, execution.get("active_workers", self.summary.get("active_workers", 1))))
        elif self.phase == "baseline":
            self.summary["eta"] = {"available": False, "lower_seconds": None, "upper_seconds": None,
                "basis": "Zuerst werden die Laufzeiten der verfügbaren Netze gemessen; die Gesamt-Restzeit ist noch unbekannt."}
        completed = sum(row["status"] == "completed" for row in self.campaign["results"])
        failed = sum(row["status"] != "completed" for row in self.campaign["results"])
        self.summary["counts"].update(completed=completed, failed=failed)
        planned = self.summary["counts"].get("planned", 0)
        self.summary["progress"] = min(1., (completed+failed)/planned) if planned else None
        self.summary["warnings_count"] = len(self.campaign.get("plan", {}).get("exclusions", []))+len(self.campaign["failures"])
        if force or time.monotonic()-self.last_write >= 1:
            write_json(self.folder / "summary.json", self.summary)
            write_status_snapshot(self.data_dir, status_index([self.summary, *self.other_summaries], self.identifier, stamp))
            self.last_write = time.monotonic()

    def save(self):
        write_json(self.folder / "campaign.json", self.campaign)
        self.emit(force=True)

    def job(self, profile, topology, phase, trial=None, parameters=None, report_path=None):
        config = copy.deepcopy(profile["config"])
        config.update(topology=topology, topology_id=topology["id"], topology_ids=[topology["id"]], topologies=[topology],
                      optimization={"enabled": False})
        if topology.get("family") == "feature_lda":
            config["device"] = "cpu"
        if phase == "registration":
            config["device"] = "cpu"
        if parameters:
            config.update(parameters, segment_lengths=[parameters["segment_length"]],
                          learning_rates=[parameters["learning_rate"]], batch_sizes=[parameters["batch_size"]])
        signature = digest({"request": self.request["sha256"], "profile": profile["id"], "phase": phase,
                            "trial": trial, "config": config, "report_path": report_path})
        identifier = signature[:32]
        root = self.folder / "jobs" / identifier
        attempts = sorted(root.glob("attempt-*/campaign-result.json"))
        for path in reversed(attempts):
            try:
                cached = read_json(path)
                if cached.get("job_signature") == signature and cached.get("sha256") == digest(cached["report"]):
                    return {"id": identifier, "profile_id": profile["id"], "topology_id": topology["id"],
                            "phase": phase, "trial": trial, "config": config, "cached": cached["report"],
                            "result_path": str(path), "signature": signature}
            except (OSError, ValueError, KeyError):
                continue
        attempt = len(list(root.glob("attempt-*")))+1
        output = root / f"attempt-{attempt:04d}"
        job = {"id": identifier, "profile_id": profile["id"], "topology_id": topology["id"], "phase": phase,
            "trial": trial, "config": config, "output_dir": str(output), "signature": signature,
            "stall_watchdog": True, "expected_step_seconds": None,
            "kwargs": {"phase": phase if phase in {"final_test", "registration"} else "candidate",
                       "job_signature": signature, "report_path": report_path, "data_dir": str(self.data_dir),
                       "campaign_id": self.identifier, "profile_id": profile["id"]},
            "result_path": str(output / "campaign-result.json")}
        return job

    def record(self, job, outcome):
        previous = next((row for row in self.campaign["results"] if row["job_id"] == job["id"]), {})
        duration = outcome.get("elapsed_seconds", 0.) or previous.get("duration_seconds", 0.)
        row = {"job_id": job["id"], "profile_id": job.get("profile_id"), "topology_id": job.get("topology_id"),
               "phase": job["phase"], "trial": job.get("trial"), "status": outcome["status"],
               "duration_seconds": duration, "config": {key: value for key, value in job["config"].items()
                                                          if key not in {"recordings", "topologies", "dataset_plan"}},
               "report_path": job.get("result_path"), "reason_code": None,
               "dataset_plan_sha256": job["config"].get("dataset_plan", {}).get("sha256")}
        if outcome["status"] == "completed":
            report = outcome["report"]
            row.update(validation=_validation(report), metrics=report.get("metrics", {}), score=report.get("score"))
            measured_device = report.get("config", {}).get("device")
            if measured_device in {"cpu", "cuda"}:
                row["config"]["device"] = measured_device
            if report.get("model_id"):
                row["model_id"] = report["model_id"]
            if row["duration_seconds"] > 0:
                self.history.setdefault(job["phase"], []).append(row["duration_seconds"])
        else:
            code = "step_timeout" if outcome["status"] == "timed_out" else "job_failed"
            row.update(reason_code=code, error=outcome.get("error"))
            self.campaign["failures"].append({key: row.get(key) for key in
                ("job_id", "profile_id", "topology_id", "phase", "reason_code", "duration_seconds", "error")})
        self.campaign["results"] = [old for old in self.campaign["results"] if old["job_id"] != job["id"]]+[row]
        self.stage_done += 1
        self.save()
        return row

    def execute(self, jobs, phase):
        from .execution import execute_jobs
        self.phase, self.stage_jobs, self.stage_done = phase, jobs, 0
        rows, pending = [], []
        for job in jobs:
            if "cached" in job:
                rows.append(self.record(job, {"status": "completed", "report": job["cached"], "elapsed_seconds": 0}))
            else:
                previous = next((row for row in self.campaign["results"] if row["job_id"] == job["id"] and row["status"] in {"failed", "timed_out"}), None)
                if previous:
                    rows.append(previous)
                    self.stage_done += 1
                else:
                    pending.append(job)
        self.emit(force=True)
        for offset in range(0, len(pending), 64):
            batch = pending[offset:offset+64]
            for job in batch:
                measured = self.history.get(phase, [])
                if not measured and phase == "optimization":
                    measured = self.history.get("baseline", [])
                job["expected_step_seconds"] = statistics.median(measured) if measured else None
            by_index = {index: job for index, job in enumerate(batch)}
            recorded = set()
            def progress(update):
                self.emit(update)
                result = update.get("execution_job_result")
                if result and result.get("index") in by_index and result["index"] not in recorded:
                    job = by_index[result["index"]]
                    copied = dict(result)
                    if result["status"] == "completed":
                        copied["report"] = read_json(job["result_path"])["report"]
                    rows.append(self.record(job, copied))
                    recorded.add(result["index"])
            try:
                # The CPU-only feature baseline must not turn GPU discovery off
                # for the neural jobs sharing its batch. Reserve for the largest
                # planned input while retaining each job's own device request.
                base = {**batch[0]["config"], "device": self.config["device"], "execution": self.config["execution"]}
                base["classes"] = max((job["config"].get("classes", []) for job in batch), key=len)
                base["segment_lengths"] = [max(job["config"].get("dataset_plan", {}).get("anchor_samples",
                                                job["config"].get("segment_length", 256)) for job in batch)]
                result = execute_jobs(batch, base, progress, axis="campaign", fail_fast=False,
                                      _runner=campaign_job_runner)
                for index, outcome in enumerate(result["outcomes"]):
                    if index not in recorded:
                        rows.append(self.record(batch[index], outcome))
            except CampaignCancelled:
                raise
            except Exception as exc:
                for index, job in by_index.items():
                    if index not in recorded:
                        rows.append(self.record(job, {"status": "failed", "error": str(exc)}))
        return rows

    def prepare(self):
        from .execution import execute_jobs
        self.phase = "inventory"
        config = {**self.config, "source": "synthetic", "topology_id": "feature-lda",
                  "topology": {"family": "feature_lda"}, "classes": ["AM", "FM"],
                  "segment_length": 256, "segment_lengths": [256], "device": "cpu",
                  "execution": {**self.config["execution"], "max_workers": 1, "gpu_workers": 0}}
        previous = read_json(self.folder / "inventory.json") if (self.folder / "inventory.json").is_file() else None
        result = execute_jobs([{"id": "planning", "config": config,
            "output_dir": str(self.folder / "inventory-attempts" / str(time.time_ns())), "stall_watchdog": True,
            "kwargs": {"phase": "planning", "request": self.request, "data_dir": str(self.data_dir)}}],
            config, self.emit, axis="inventory", _runner=campaign_job_runner)
        outcome = result["outcomes"][0]
        if outcome["status"] != "completed":
            raise ValueError("Datensatzplanung fehlgeschlagen: " + str(outcome.get("error")))
        inventory = outcome["report"]
        if previous is not None:
            if inventory["fingerprints"] != previous["fingerprints"] or inventory["software"].get("source_fingerprint_sha256") != previous["software"].get("source_fingerprint_sha256"):
                raise ValueError("Quellen oder Software wurden seit der Planung verändert; neue Kampagne starten.")
            inventory = previous
        else:
            write_json(self.folder / "inventory.json", inventory)
        plan = copy.deepcopy(inventory["plan"])
        # Registry batches above 50 models share one frozen comparison. Merge
        # them here: one dataset gets exactly one Top-10 selection/ranking.
        grouped = {}
        aliases = {}
        for profile in plan.get("profiles", []):
            key = profile.get("comparison_group_id", profile["id"])
            aliases[profile["id"]] = key
            if key not in grouped:
                grouped[key] = copy.deepcopy(profile)
                grouped[key]["id"] = key
                grouped[key]["original_profile_ids"] = [profile["id"]]
            else:
                merged = grouped[key]
                merged["original_profile_ids"].append(profile["id"])
                known = set(merged["config"]["topology_ids"])
                for topology in profile["config"]["topologies"]:
                    if topology["id"] not in known:
                        merged["config"]["topologies"].append(topology)
                        merged["config"]["topology_ids"].append(topology["id"])
                        known.add(topology["id"])
                merged["topology_ids"] = merged["config"]["topology_ids"]
        plan["profiles"] = list(grouped.values())
        for row in plan.get("inventory", []):
            row["profile_ids"] = list(dict.fromkeys(aliases.get(identifier, identifier) for identifier in row.get("profile_ids", [])))
        self.campaign["plan"] = plan
        self.campaign["provenance"] = {"software": inventory["software"], "hardware_at_queue": inventory.get("hardware_at_queue"),
                                       "inventory_sha256": digest(inventory["fingerprints"])}
        profiles = plan.get("profiles", [])
        count = sum(len(profile["config"]["topologies"]) for profile in profiles)
        searches = sum(min(self.config["optimization_top_k"], len(profile["config"]["topologies"]))*self.config["optimization_trials"] for profile in profiles)
        self.summary["counts"].update(planned=count*2+searches, excluded=len(self.campaign["plan"].get("exclusions", [])))
        self.summary["base_counts"] = {"recordings": len(inventory["fingerprints"]), "labels": sum(row["verified"] for row in inventory["fingerprints"])}
        self.save()
        return profiles

    def run(self):
        from .optimization import sample_configurations
        profiles = self.prepare()
        if not profiles:
            self.campaign["failures"].append({"reason_code": "no_evaluable_profiles", "phase": "inventory"})
            return
        baseline = []
        for profile in profiles:
            for topology in profile["config"]["topologies"]:
                baseline.append(self.job(profile, topology, "baseline"))
        baseline_rows = self.execute(baseline, "baseline")
        search_jobs = []
        top_by_profile = {}
        for profile in profiles:
            rows = [row for row in baseline_rows if row["profile_id"] == profile["id"] and row["status"] == "completed" and _rank_key(row) is not None]
            rows.sort(key=_rank_key, reverse=True)
            # Topology-only batches with the same comparison group share the
            # data plan; duplicate profiles still keep their own transparent run.
            selected = rows[:self.config["optimization_top_k"]]
            top_by_profile[profile["id"]] = [row["topology_id"] for row in selected]
            for row in selected:
                topology = next(t for t in profile["config"]["topologies"] if t["id"] == row["topology_id"])
                settings = {"enabled": True, "max_trials": self.config["optimization_trials"], "timeout_seconds": 0,
                    "objective": "score", "search_space": {"segment_lengths": profile.get("segment_lengths", self.config["segment_lengths"]),
                    "batch_sizes": [16, 32, 64], "epochs": [5, 10, 20]}}
                for index, parameters in enumerate(sample_configurations(settings, self.config["seed"], topology["family"])):
                    search_jobs.append(self.job(profile, topology, "optimization", index+1, parameters))
        self.campaign["optimization_selection"] = top_by_profile
        self.future_jobs = [{"id": "future-final-"+row["job_id"], "phase": "final_test", "profile_id": row["profile_id"],
                             "topology_id": row["topology_id"], "config": row["config"]}
                            for row in baseline_rows if row["status"] == "completed" and _rank_key(row) is not None]
        self.summary["counts"]["planned"] = len(baseline_rows)+len(search_jobs)+sum(row["status"] == "completed" for row in baseline_rows)
        optimized = self.execute(search_jobs, "optimization") if search_jobs else []
        selections, final_jobs = [], []
        for profile in profiles:
            for topology in profile["config"]["topologies"]:
                candidates = [row for row in baseline_rows+optimized if row["profile_id"] == profile["id"] and row["topology_id"] == topology["id"]
                              and row["status"] == "completed" and _rank_key(row) is not None]
                if candidates:
                    selected = max(candidates, key=_rank_key)
                    selections.append({"profile_id": profile["id"], "topology_id": topology["id"], "job_id": selected["job_id"],
                                       "validation": selected["validation"], "score": selected["score"]})
                    final_jobs.append(self.job(profile, topology, "final_test", report_path=selected["report_path"]))
        write_json(self.folder / "selection.json", {"selection_source": "validation_only", "models": selections,
                                                   "sha256": digest(selections), "frozen_at": now()})
        self.campaign["selection"] = selections
        self.future_jobs = []
        self.summary["counts"]["planned"] = len(baseline_rows)+len(optimized)+len(final_jobs)
        finalized = self.execute(final_jobs, "final_test") if final_jobs else []
        self.finish_profiles(profiles, finalized, baseline_rows+optimized)

    def finish_profiles(self, profiles, finalized, candidates):
        from .db import Store
        store = Store(self.data_dir / "library.sqlite3")
        self.future_jobs = None
        registration_jobs = []
        for profile in profiles:
            for row in finalized:
                if row["profile_id"] == profile["id"] and row["status"] == "completed":
                    topology = next(t for t in profile["config"]["topologies"] if t["id"] == row["topology_id"])
                    job = self.job(profile, topology, "registration", report_path=row["report_path"])
                    registration_jobs.append(job)
        self.summary["counts"]["planned"] += len(registration_jobs)
        registrations = self.execute(registration_jobs, "registration") if registration_jobs else []
        registered = {(row["profile_id"], row["topology_id"]): row.get("model_id")
                      for row in registrations if row["status"] == "completed"}
        experiments = []
        for profile in profiles:
            rows = [row for row in finalized if row["profile_id"] == profile["id"] and row["status"] == "completed"]
            rows.sort(key=_rank_key, reverse=True)
            accuracy_rows = sorted(rows, key=lambda row: ((row.get("validation") or {}).get("balanced_accuracy", 0),
                (row.get("validation") or {}).get("macro_f1", 0), -(row.get("metrics") or {}).get("model_bytes", 0)), reverse=True)
            accuracy_ranks = {row["topology_id"]: index+1 for index, row in enumerate(accuracy_rows)}
            comparisons = []
            for rank, row in enumerate(rows, 1):
                report = read_json(row["report_path"])["report"]
                model_id = registered.get((profile["id"], row["topology_id"]))
                if model_id:
                    metadata = store.get("model", model_id)
                    store.put("model", model_id, {**metadata, "score_rank": rank, "accuracy_rank": accuracy_ranks[row["topology_id"]]})
                row["model_id"] = model_id
                topology = report["topology"]
                trials = [trial for trial in candidates if trial["profile_id"] == profile["id"] and trial["topology_id"] == row["topology_id"] and trial["phase"] == "optimization"]
                report["optimization"] = {"enabled": bool(trials), "method": "random", "objective": "score", "timeout_seconds": 0,
                    "max_trials": self.config["optimization_trials"], "planned_trials": len(trials),
                    "completed_trials": sum(t["status"] == "completed" for t in trials),
                    "failed_trials": sum(t["status"] == "failed" for t in trials),
                    "timed_out_trials": sum(t["status"] == "timed_out" for t in trials),
                    "trials": [{"trial": t["trial"], "status": t["status"], "config": t["config"], "validation": t.get("validation"),
                                "metrics": t.get("metrics", {}), "score": t.get("score"), "objective_value": (t.get("score") or {}).get("total")}
                               for t in trials], "test_evaluations": 1, "best_config": report["config"]}
                comparisons.append({"topology_id": row["topology_id"], "name": topology["name"], "family": topology["family"],
                    "model_id": model_id, "metrics": report["metrics"], "score": report["score"], "validation": row["validation"],
                    "score_rank": rank, "accuracy_rank": accuracy_ranks[row["topology_id"]], "report": report})
                self.emit({"stage": "register_models", "topology_id": row["topology_id"], "progress": rank/max(1, len(rows))})
            ranking = [row["topology_id"] for row in rows]
            self.campaign["rankings_by_profile"][profile["id"]] = {"score": ranking,
                "accuracy": [row["topology_id"] for row in accuracy_rows], "source": "validation_only"}
            if comparisons:
                selected = copy.deepcopy(comparisons[0]["report"])
                selected.update(comparison=comparisons, rankings={"score": ranking, "accuracy": [row["topology_id"] for row in accuracy_rows]}, selected_topology_id=ranking[0],
                                recommended_topology_ids=ranking[:3], selection_objective="score")
                fingerprints = {row["id"]: row for row in read_json(self.folder / "inventory.json")["fingerprints"]}
                experiments.append({"profile_id": profile["id"], "id": digest([self.identifier, profile["id"]])[:32],
                    "status": "completed", "config": profile["config"], "report": selected,
                    "provenance": self.campaign["provenance"], "dataset_inventory":
                    [{**entry, **fingerprints.get(entry["id"], {})} for entry in profile["config"]["recordings"]]})
        self.campaign["profile_experiments"] = experiments
        self.campaign["model_results"] = finalized
        self.save()

    def paper(self, upload=True):
        try:
            self._paper(upload)
        except CampaignCancelled:
            raise
        except Exception as exc:
            from .publication import safe_error
            self.summary["publication"] = {"status": "failed", "error": safe_error(exc), "finished_at": now()}
            self.campaign["publication"] = self.summary["publication"]
            self.campaign["failures"].append({"reason_code": "publication_failed", "phase": "publication", "error": str(exc)})

    def _paper(self, upload=True):
        from .execution import execute_jobs
        self.phase = "publication"
        self.future_jobs, self.stage_jobs = None, []
        self.summary["publication"] = {"status": "preparing"}
        self.emit(force=True)
        write_json(self.folder / "campaign.json", self.campaign)
        config = {**self.config, "source": "synthetic", "topology_id": "feature-lda", "topology": {"family": "feature_lda"},
                  "classes": ["AM", "FM"], "device": "cpu", "segment_length": 256, "segment_lengths": [256],
                  "execution": {**self.config["execution"], "mode": "serial"}}
        if not upload:
            config["github_publication"] = {**config["github_publication"], "enabled": False}
        outcomes = execute_jobs([{"id": "paper", "config": config, "output_dir": str(self.folder / "publication-attempts" / str(time.time_ns())),
            "stall_watchdog": True, "kwargs": {"phase": "publication", "campaign_path": str(self.folder / "campaign.json"),
                "campaign_id": self.identifier, "data_dir": str(self.data_dir)}}], config, self.emit, axis="publication", _runner=campaign_job_runner)
        outcome = outcomes["outcomes"][0]
        self.paper_written = (self.folder / "paper-index.json").is_file()
        if outcome["status"] != "completed":
            raise ValueError("Paper-Paket/Upload fehlgeschlagen: " + str(outcome.get("error")))
        result = outcome["report"]["publication"]
        self.campaign["publication"] = result
        self.summary["publication"] = {key: result[key] for key in
            ("status", "repository", "branch", "commit_sha", "url", "directory", "file_count", "total_bytes", "error") if key in result}


def campaign_entry(data_dir, identifier, action="run"):
    from .campaign_lease import acquire, identity
    if hasattr(os, "setsid"):
        os.setsid()
    if hasattr(os, "nice"):
        os.nice(5)
    try:
        lease = acquire(data_dir)
    except BlockingIOError:
        folder = Path(data_dir) / "campaigns" / identifier
        summary = read_json(folder / "summary.json", 65536)
        summary.update(status="failed", phase="complete", reason_code="controller_busy", finished_at=now())
        write_json(folder / "summary.json", summary)
        return
    write_json(Path(data_dir) / "campaigns" / "controller.json", identity(identifier))
    coordinator = Coordinator(data_dir, identifier)
    def cancelled(*_):
        raise CampaignCancelled("Hintergrunddienst beendet")
    signal.signal(signal.SIGTERM, cancelled)
    final_status = coordinator.campaign.get("status", "completed") if action == "publish" else "completed"
    try:
        if action != "publish":
            coordinator.run()
        if action != "publish" and (coordinator.campaign["failures"] or coordinator.campaign.get("plan", {}).get("exclusions")):
            final_status = "completed_with_warnings"
        if action != "publish" and not any(row.get("phase") == "final_test" and row.get("status") == "completed" for row in coordinator.campaign["results"]):
            final_status = "failed"
        coordinator.campaign.update(status=final_status, finished_at=now())
        coordinator.paper()
    except CampaignCancelled:
        final_status = "cancelled"
    except Exception as exc:
        final_status = "failed"
        coordinator.campaign["failures"].append({"reason_code": "planning_failed" if coordinator.phase == "inventory" else "job_failed",
                                               "phase": coordinator.phase, "error": str(exc)})
        coordinator.campaign.update(status=final_status, finished_at=now())
        try:
            coordinator.paper()
        except Exception:
            pass
    finally:
        coordinator.ignore_cancel = True
        if not coordinator.paper_written:
            try:
                coordinator.paper(upload=False)
            except Exception:
                coordinator.summary["publication"] = {"status": "failed", "error": "Lokales Paper-Paket konnte nicht erstellt werden."}
        coordinator.campaign.update(status=final_status, finished_at=now())
        coordinator.summary.update(status=final_status, phase="complete", finished_at=now(), controller_heartbeat_at=now(),
                                   progress=1. if final_status.startswith("completed") else coordinator.summary.get("progress"),
                                   publication=coordinator.summary.get("publication", {"status": "failed"}))
        coordinator.summary.update(workers=[], active_workers=0)
        coordinator.summary["eta"] = {"available": final_status.startswith("completed"), "lower_seconds": 0., "upper_seconds": 0., "basis": "Kampagne beendet"}
        coordinator.summary["warnings_count"] = len(coordinator.campaign["failures"])+len(coordinator.campaign.get("plan", {}).get("exclusions", []))
        write_json(coordinator.folder / "campaign.json", coordinator.campaign)
        write_json(coordinator.folder / "summary.json", coordinator.summary)
        try:
            from .campaign_status import write_status_snapshot
            write_status_snapshot(data_dir, status_index([coordinator.summary, *coordinator.other_summaries], None, now()))
        except OSError:
            pass
        lease.close()
