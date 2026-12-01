"""OS-owned controller lease shared by every backend using one library."""
from __future__ import annotations

import json
import os
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None


def acquire(data_dir):
    if fcntl is None:
        raise RuntimeError("Automatik-Kampagnen benötigen Linux-/WSL-Dateisperren.")
    path = Path(data_dir) / "campaigns" / "controller.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Kampagnensperre darf kein symbolischer Link sein.")
    handle = path.open("a+b")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        handle.close()
        raise
    return handle


def owner(data_dir):
    """A held OS lock is authoritative, even if its small identity is stale."""
    try:
        handle = acquire(data_dir)
    except BlockingIOError:
        path = Path(data_dir) / "campaigns" / "controller.json"
        try:
            if path.is_symlink() or path.stat().st_size > 4096:
                return {"status": "running", "phase": "controller_startup"}
            value = json.loads(path.read_text(encoding="utf-8"))
            identifier = value.get("id")
            if isinstance(identifier, str) and len(identifier) == 32 and all(ch in "0123456789abcdef" for ch in identifier):
                return value
        except (OSError, ValueError):
            pass
        return {"status": "running", "phase": "controller_startup"}
    else:
        handle.close()
        return None


def identity(identifier):
    import psutil
    import uuid
    nonce = uuid.uuid4().hex
    os.environ["SIGNALCLASSIFIER_CAMPAIGN_CONTROLLER"] = nonce
    return {"id": identifier, "pid": os.getpid(), "process_start_time": psutil.Process().create_time(), "nonce": nonce}


def cleanup_orphans(data_dir):
    """Stop only verified descendants of a dead controller, before a new lease.

    PID alone is never sufficient. Spawned workers inherit a fresh per-attempt
    nonce and session; the OS lock excludes a concurrently running controller.
    """
    import psutil
    try:
        handle = acquire(data_dir)
    except BlockingIOError:
        return
    try:
        path = Path(data_dir) / "campaigns" / "controller.json"
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 4096:
            return
        value = json.loads(path.read_text(encoding="utf-8"))
        nonce, pid, started = value.get("nonce"), value.get("pid"), value.get("process_start_time")
        if not isinstance(nonce, str) or len(nonce) != 32 or type(pid) is not int or not isinstance(started, (float, int)):
            return
        processes = []
        for process in psutil.process_iter(["pid", "create_time", "uids"]):
            try:
                if (process.pid != pid and process.info["create_time"] >= started
                        and process.info["uids"].real == os.getuid()
                        and os.getsid(process.pid) == pid
                        and process.environ().get("SIGNALCLASSIFIER_CAMPAIGN_CONTROLLER") == nonce):
                    process.terminate()
                    processes.append(process)
            except (psutil.Error, ProcessLookupError, PermissionError):
                continue
        _, alive = psutil.wait_procs(processes, timeout=2)
        for process in alive:
            try:
                process.kill()  # psutil rechecks process identity before signalling.
            except psutil.Error:
                pass
        psutil.wait_procs(alive, timeout=1)
    finally:
        handle.close()
