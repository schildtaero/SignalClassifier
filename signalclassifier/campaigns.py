"""Durable automatic studies; the web process only handles small summaries."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import signal
import threading
import time
import uuid

TERMINAL = {"completed", "completed_with_warnings", "failed", "cancelled", "interrupted"}


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path, maximum=64 * 1024**2):
    path = Path(path)
    if path.is_symlink() or path.stat().st_size > maximum:
        raise ValueError("Kampagnendatei ist nicht regulär oder überschreitet die Lesegrenze.")
    return json.loads(path.read_text(encoding="utf-8"))


def compact_summary(row):
    keys = ("id", "created_at", "finished_at", "status", "phase", "profile_id", "topology_id", "trial", "epoch",
            "counts", "progress", "last_progress_at", "controller_heartbeat_at", "warnings_count", "eta", "base_counts",
            "reason_code", "active_workers")
    small = {key: copy.deepcopy(row[key]) for key in keys if key in row}
    publication = row.get("publication") or {}
    small["publication"] = {key: publication[key] for key in
        ("status", "repository", "branch", "commit_sha", "url", "directory", "file_count", "total_bytes", "error") if key in publication}
    if row.get("status") not in TERMINAL:
        small["workers"] = copy.deepcopy(row.get("workers", [])[:8])
    return small


def status_index(summaries, active_id=None, stamp=None):
    values = sorted(summaries, key=lambda row: row.get("created_at", ""), reverse=True)
    values.sort(key=lambda row: row.get("id") != active_id)
    retained = [compact_summary(row) for row in values[:16]]
    result = {"schema_version": 1, "controller_heartbeat_at": stamp,
              "active_campaign_id": active_id, "campaigns": retained,
              "omitted_count": max(0, len(values)-len(retained))}
    while len(json.dumps(result, ensure_ascii=False).encode()) > 60*1024 and len(retained) > 1:
        retained.pop()
        result["omitted_count"] += 1
    return result


def normalize_config(payload):
    from .publication import normalize_publication
    from .execution import normalize_execution
    allowed = {"allow_same_session", "seed", "optimization_top_k", "optimization_trials", "device",
               "segment_lengths", "github_publication", "execution", "epochs", "samples_per_class"}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError("Unbekannte Automatik-Einstellungen.")
    c = copy.deepcopy(payload)
    c.setdefault("allow_same_session", True)
    if type(c["allow_same_session"]) is not bool:
        raise ValueError("allow_same_session muss boolesch sein.")
    for key, default, low, high in (("seed", 42, 0, 2**31-1), ("optimization_top_k", 10, 1, 10),
                                     ("optimization_trials", 30, 1, 50), ("epochs", 8, 1, 100),
                                     ("samples_per_class", 64, 12, 1000)):
        value = c.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key}: Ganzzahl zwischen {low} und {high} erforderlich.")
        c[key] = value
    c.setdefault("device", "auto")
    if c["device"] not in {"auto", "cpu", "cuda"}:
        raise ValueError("device muss auto, cpu oder cuda sein.")
    lengths = c.get("segment_lengths", [512, 1024, 2048, 4096])
    if not isinstance(lengths, list) or not 1 <= len(lengths) <= 8 or any(type(n) is not int or not 256 <= n <= 65536 for n in lengths):
        raise ValueError("1–8 Segmentlängen zwischen 256 und 65536 Samples wählen.")
    c["segment_lengths"] = sorted(set(lengths))
    c["execution"] = normalize_execution(c)
    c["github_publication"] = normalize_publication(c.get("github_publication", {"enabled": True}))
    return c


class CampaignManager:
    """One background controller, no training or archive decoding in hot APIs."""
    def __init__(self, data_dir, *, _target=None):
        self.data_dir = Path(data_dir).resolve()
        self.root = self.data_dir / "campaigns"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._process = None
        self._service = None
        self._target = _target
        self._identifier = None
        self._reap_thread = None
        self._closing = False
        self._action_threads = {}
        from .campaign_lease import owner, cleanup_orphans
        cleanup_orphans(self.data_dir)
        existing = owner(self.data_dir)
        for folder in self.root.iterdir():
            if folder.is_dir() and len(folder.name) == 32 and (folder / "summary.json").is_file():
                try:
                    summary = read_json(folder / "summary.json", 65536)
                    if summary.get("status") in ("queued", "running", "cancelling", "resuming", "publishing"):
                        if existing and existing.get("id") == folder.name:
                            continue
                        summary.update(status="interrupted", phase="interrupted", controller_heartbeat_at=None,
                                       interrupted_at=now(), reason_code="interrupted")
                        write_json(folder / "summary.json", summary)
                except (OSError, ValueError):
                    continue

    def _folder(self, identifier):
        if not isinstance(identifier, str) or len(identifier) != 32 or any(ch not in "0123456789abcdef" for ch in identifier):
            raise ValueError("Ungültige Kampagnenkennung.")
        folder = self.root / identifier
        if not folder.is_dir() or folder.is_symlink():
            raise FileNotFoundError("Kampagne nicht gefunden.")
        return folder

    def _summaries(self):
        values = []
        for path in self.root.glob("*/summary.json"):
            try:
                if path.parent.is_symlink():
                    continue
                row = read_json(path, 65536)
                if isinstance(row, dict):
                    values.append(row)
            except (OSError, ValueError):
                continue
        return sorted(values, key=lambda row: row.get("created_at", ""), reverse=True)

    def summaries(self):
        with self.lock:
            values = self._summaries()
            return {"campaigns": [compact_summary(row) for row in values[:100]], "omitted_count": max(0, len(values)-100)}

    def active(self):
        with self.lock:
            from .campaign_lease import owner
            existing = owner(self.data_dir)
            if existing:
                try:
                    return read_json(self.root / existing["id"] / "summary.json", 65536)
                except (KeyError, OSError, ValueError):
                    return existing
            if self._process is None or not self._process.is_alive():
                return None
            try:
                return read_json(self.root / self._identifier / "summary.json", 65536)
            except (OSError, ValueError):
                return {"id": self._identifier, "status": "running", "phase": "initializing"}

    def status_stream(self, origin):
        with self.lock:
            if self._service is None:
                from .campaign_status import CampaignStatusService
                self._service = CampaignStatusService(self.data_dir, origin=origin)
                self._publish_index()
                return self._service.start()
            return self._service.start()

    def _publish_index(self):
        from .campaign_status import write_status_snapshot
        values = self._summaries()
        active = self.active()
        write_status_snapshot(self.data_dir, status_index(values, (active or {}).get("id"), (active or {}).get("controller_heartbeat_at")))

    def start(self, payload, topologies):
        config = normalize_config(payload)
        with self.lock:
            if self._closing or self.active() or any(thread.is_alive() for thread in self._action_threads.values()):
                raise ValueError("Eine Kampagne oder ihre Veröffentlichung läuft bereits.")
            from .campaign_lease import cleanup_orphans
            cleanup_orphans(self.data_dir)
            identifier = uuid.uuid4().hex
            folder = self.root / identifier
            folder.mkdir()
            request = {"schema_version": 1, "id": identifier, "created_at": now(),
                       "config": config, "topologies": copy.deepcopy(topologies)}
            request["sha256"] = digest(request)
            write_json(folder / "request.json", request)
            summary = {"id": identifier, "created_at": request["created_at"], "status": "queued", "phase": "inventory",
                "counts": {"planned": 0, "completed": 0, "failed": 0, "excluded": 0}, "progress": None,
                "last_progress_at": None, "controller_heartbeat_at": None, "warnings_count": 0,
                "eta": {"available": False, "lower_seconds": None, "upper_seconds": None, "basis": "Noch keine Phasenmessung"},
                "publication": {"status": "pending" if config["github_publication"]["enabled"] else "disabled"}}
            write_json(folder / "summary.json", summary)
            self._launch(identifier, "run")
            return summary

    def _launch(self, identifier, action):
        from .campaign_worker import campaign_entry
        self._identifier = identifier
        folder = self._folder(identifier)
        (folder / "cancel.json").unlink(missing_ok=True)
        process = mp.get_context("spawn").Process(target=self._target or campaign_entry,
            args=(str(self.data_dir), identifier, action), name="signalclassifier-campaign")
        process.start()
        self._process = process
        self._publish_index()
        self._reap_thread = threading.Thread(target=self._reap, args=(process, identifier), daemon=True)
        self._reap_thread.start()

    def _reap(self, process, identifier):
        process.join()
        with self.lock:
            if self._process is not process:
                return
            from .campaign_lease import cleanup_orphans
            cleanup_orphans(self.data_dir)
            try:
                folder = self._folder(identifier)
                summary = read_json(folder / "summary.json", 65536)
                if summary.get("status") not in TERMINAL:
                    summary.update(status="interrupted", phase="interrupted", controller_heartbeat_at=None,
                                   reason_code="worker_exit", interrupted_at=now())
                    write_json(folder / "summary.json", summary)
            except (OSError, ValueError):
                pass
            if self._process is process:
                self._process = None
                self._publish_index()

    def cancel(self, identifier):
        with self.lock:
            folder = self._folder(identifier)
            if not self.active() or identifier != self.active().get("id"):
                raise ValueError("Diese Kampagne läuft nicht.")
            write_json(folder / "cancel.json", {"requested_at": now()})
            return {"id": identifier, "status": "cancelling"}

    def resume(self, identifier):
        with self.lock:
            folder = self._folder(identifier)
            summary = read_json(folder / "summary.json", 65536)
            if self.active() or summary.get("status") not in {"interrupted", "cancelled", "failed"}:
                raise ValueError("Nur eine beendete oder unterbrochene Kampagne ohne weiteren aktiven Lauf kann wiederaufgenommen werden.")
            summary.update(status="resuming", phase="inventory", reason_code=None)
            write_json(folder / "summary.json", summary)
            self._launch(identifier, "resume")
            return summary

    def detail(self, identifier):
        folder = self._folder(identifier)
        path = folder / "campaign.json"
        value = read_json(path) if path.is_file() else {"id": identifier, "config": read_json(folder / "request.json")["config"]}
        return {**value, **read_json(folder / "summary.json", 65536)}

    def publish(self, identifier):
        with self.lock:
            folder = self._folder(identifier)
            if self.active():
                raise ValueError("Veröffentlichung nach Abschluss der laufenden Kampagne erneut versuchen.")
            summary = read_json(folder / "summary.json", 65536)
            if summary.get("status") not in TERMINAL:
                raise ValueError("Kampagne noch nicht abgeschlossen.")
            if not read_json(folder / "request.json")["config"]["github_publication"]["enabled"]:
                raise ValueError("GitHub-Veröffentlichung ist für diese Kampagne ausgeschaltet.")
            summary["publication"] = {"status": "publishing"}
            write_json(folder / "summary.json", summary)
            self._launch(identifier, "publish")
            return {"id": identifier, "publication": {"status": "publishing"}}

    def paper_files(self, identifier):
        folder = self._folder(identifier)
        manifest = read_json(folder / "paper-index.json", 1024*1024)
        files = {}
        total = 0
        for name in manifest["files"]:
            path = folder / "paper" / name
            if path.is_symlink() or not path.resolve().is_relative_to((folder / "paper").resolve()):
                raise ValueError("Ungültiger Paper-Pfad.")
            size = path.stat().st_size
            if size > 8*1024**2 or total+size > 64*1024**2:
                raise ValueError("Paper-Paket überschreitet die Größenbegrenzung.")
            files[name] = path.read_bytes()
            total += size
        return files

    def close(self):
        self._closing = True
        process = self._process
        if process and process.is_alive():
            try:
                write_json(self.root / self._identifier / "cancel.json", {"requested_at": now()})
            except OSError:
                pass
            process.join(timeout=3)
            if process.is_alive():
                try:
                    if hasattr(os, "killpg") and os.getpgid(process.pid) == process.pid:
                        os.killpg(process.pid, signal.SIGTERM)
                    else:
                        process.terminate()
                except ProcessLookupError:
                    pass
                process.join(timeout=2)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1)
        if self._service:
            self._service.close()
