"""Small independent localhost status server and semantic step watchdog.

Only the standard library is imported. The server never constructs Runtime,
opens the experiment database, or imports a numerical/training framework.
It reads one bounded atomic JSON index; slow clients have no message queue.
"""
from __future__ import annotations

import hmac
import json
import math
import os
from pathlib import Path
import secrets
import selectors
import signal
import stat as stat_module
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


MAX_SNAPSHOT_BYTES = 64 * 1024
MAX_CAMPAIGNS = 16
MAX_CONNECTIONS = 16
MAX_SSE_CLIENTS = 8
STALE_SECONDS = 5.


def _utcnow():
    return datetime.now(timezone.utc).isoformat()


def _valid_origin(origin):
    if not isinstance(origin, str) or len(origin) > 1024:
        raise ValueError("Ein exakter HTTP-/HTTPS-Origin ist erforderlich.")
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError as exc:
        raise ValueError("Ungültiger Status-Origin.") from exc
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path or parts.query or parts.fragment
            or any(ord(char) < 33 or ord(char) > 126 for char in origin)
            or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("Origin muss exakt Schema und Host mit optionalem Port enthalten, ohne Pfad oder Zugangsdaten.")
    return origin


def controller_age(snapshot, file_age, wall_time=None):
    """Rewriting an index must not freshen an old controller heartbeat."""
    if not isinstance(snapshot, dict) or not snapshot.get("active_campaign_id"):
        return file_age
    raw = snapshot.get("controller_heartbeat_at")
    if isinstance(raw, str):
        try:
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                elapsed = max(0., (time.time() if wall_time is None else wall_time)-stamp.timestamp())
                return max(file_age or 0., elapsed)
        except (ValueError, OverflowError):
            pass
    return file_age


def _snapshot_bytes(snapshot):
    if not isinstance(snapshot, dict):
        raise ValueError("Kampagnenstatus muss ein JSON-Objekt sein.")
    value = {"schema_version": 1, **snapshot}
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("Unbekannte Kampagnenstatus-Schemaversion.")
    campaigns = value.get("campaigns", [])
    if not isinstance(campaigns, list) or len(campaigns) > MAX_CAMPAIGNS or any(not isinstance(item, dict) for item in campaigns):
        raise ValueError(f"Statusindex benötigt höchstens {MAX_CAMPAIGNS} kleine Kampagnenzusammenfassungen.")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("Kampagnenstatus ist kein endliches, serialisierbares JSON-Objekt.") from exc
    if len(encoded) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Kampagnenstatus überschreitet das 64-KiB-Budget; Berichte nur separat laden.")
    return encoded


def write_status_snapshot(data_dir: str | Path, snapshot: dict) -> Path:
    """One controller owns this index; publish without server IPC/backpressure.

    The caller supplies its controller heartbeat and semantic progress times.
    Filesystem modification time measures index freshness, not job progress.
    More than 16 campaigns must be summarized by the caller with an explicit
    omission count. No owner-PID/liveness decision is made here.
    """
    encoded = _snapshot_bytes(snapshot)
    path = Path(data_dir) / "campaigns" / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".status.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


class StepWatchdog:
    """Detect absence of semantic progress; never limit total campaign time.

    Freeze the expected step cost on construction. Heartbeats alone never
    reset the clock. Explicit GPU/benchmark waits pause active stall time and
    remain visible; the caller alone decides whether to terminate a process.
    """
    def __init__(self, expected_seconds: float | None = None, *, clock=time.monotonic):
        if expected_seconds is not None and (isinstance(expected_seconds, bool)
                or not isinstance(expected_seconds, (float, int))
                or not math.isfinite(expected_seconds) or expected_seconds < 0):
            raise ValueError("Erwartete Schrittdauer muss endlich und nichtnegativ sein oder unbekannt bleiben.")
        self.expected_seconds = float(expected_seconds) if expected_seconds is not None else None
        self.timeout_seconds = max(7200., 4 * (self.expected_seconds or 0.))
        if not math.isfinite(self.timeout_seconds):
            raise ValueError("Erwartete Schrittdauer ist zu groß.")
        self._clock = clock
        self._last_progress = self._now(None)
        self._last_heartbeat = None
        self._signature = None
        self._waiting_reason = None
        self._pause_start = None
        self._paused = 0.

    def _now(self, now):
        value = self._clock() if now is None else now
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("Watchdog-Zeit muss eine endliche monotone Zeit sein.")
        return float(value)

    def observe(self, signature, *, waiting_reason: str | None = None, now: float | None = None) -> dict:
        now = self._now(now)
        try:
            encoded = json.dumps(signature, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError("Fortschrittssignatur muss kleines endliches JSON sein.") from exc
        if len(encoded.encode("utf-8")) > 4096:
            raise ValueError("Fortschrittssignatur überschreitet 4 KiB.")
        if waiting_reason is not None and (not isinstance(waiting_reason, str) or not 1 <= len(waiting_reason) <= 200):
            raise ValueError("Warteursache muss 1–200 Zeichen enthalten.")
        if encoded != self._signature:
            self._signature, self._last_progress, self._paused = encoded, now, 0.
            self._pause_start = now if self._pause_start is not None else None
        if waiting_reason is not None:
            if self._pause_start is None:
                self._pause_start = now
        elif self._pause_start is not None:
            self._paused += max(0., now - self._pause_start)
            self._pause_start = None
        self._waiting_reason = waiting_reason
        return self.snapshot(now)

    def heartbeat(self, now: float | None = None) -> dict:
        self._last_heartbeat = self._now(now)
        return self.snapshot(self._last_heartbeat)

    def snapshot(self, now: float | None = None) -> dict:
        now = self._now(now)
        elapsed = max(0., now - self._last_progress)
        paused = self._paused + (max(0., now - self._pause_start) if self._pause_start is not None else 0.)
        active = max(0., elapsed - paused)
        waiting = self._pause_start is not None
        return {"timed_out": not waiting and active >= self.timeout_seconds,
                "timeout_seconds": self.timeout_seconds, "expected_seconds": self.expected_seconds,
                "no_progress_seconds": elapsed, "active_no_progress_seconds": active,
                "waiting": waiting, "waiting_reason": self._waiting_reason, "paused_seconds": paused,
                "heartbeat_age_seconds": max(0., now - self._last_heartbeat) if self._last_heartbeat is not None else None}

    def timed_out(self, now: float | None = None) -> bool:
        return self.snapshot(now)["timed_out"]


class _StatusCache:
    def __init__(self, path):
        self.path = Path(path)
        self.instance_id = secrets.token_hex(16)
        self.condition = threading.Condition()
        self.sequence = 0
        self.json = b"{}"
        self.event = b""
        self._snapshot = None
        self._signature = None
        self._error = None
        self._updated_at = None
        self._sampled_monotonic = None
        self._initial_age = 0.
        self._clock_skew = False
        self._file_lock = threading.Lock()
        self._next_heartbeat = 0.

    def _read(self, now):
        try:
            if self.path.is_symlink():
                raise ValueError("Statusdatei darf kein Symlink sein.")
            stat = self.path.stat()
            if not stat_module.S_ISREG(stat.st_mode):
                raise ValueError("Statusdatei muss eine reguläre Datei sein.")
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if signature == self._signature:
                return
            self._signature = signature
            if stat.st_size > MAX_SNAPSHOT_BYTES:
                raise ValueError("Statusdatei überschreitet 64 KiB.")
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_SNAPSHOT_BYTES + 1)
            if len(raw) > MAX_SNAPSHOT_BYTES:
                raise ValueError("Statusdatei überschreitet 64 KiB.")
            value = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Nicht endlicher Statuswert.")))
            _snapshot_bytes(value)
            wall_age = time.time() - stat.st_mtime
            with self._file_lock:
                self._snapshot, self._error = {"schema_version": 1, **value}, None
                self._updated_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
                self._initial_age, self._sampled_monotonic = max(0., wall_age), time.monotonic()
                self._clock_skew = wall_age < -1
        except FileNotFoundError:
            self._signature = None
            with self._file_lock:
                self._error = "Controller-Statusdatei noch nicht vorhanden."
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            with self._file_lock:
                self._error = str(exc)[:500]

    def read_loop(self, stop):
        # A stalled filesystem must not hold up the HTTP/heartbeat loop.
        while not stop.is_set():
            self._read(time.monotonic())
            stop.wait(.5)

    def tick(self, *, force=False):
        now = time.monotonic()
        if not force and now < self._next_heartbeat:
            return
        self._next_heartbeat = now + 1.
        with self._file_lock:
            age = self._initial_age + max(0., now - self._sampled_monotonic) if self._sampled_monotonic is not None else None
            snapshot, error, updated_at, clock_skew = self._snapshot, self._error, self._updated_at, self._clock_skew
        sequence = self.sequence + 1
        age = controller_age(snapshot, age)
        payload = {"schema_version": 1, "service_heartbeat_at": _utcnow(), "service_sequence": sequence,
                   "service_instance_id": self.instance_id, "service_pid": os.getpid(),
                   "controller_snapshot_age_seconds": age,
                   "controller_snapshot_stale": age is None or age > STALE_SECONDS or error is not None,
                   "snapshot_updated_at": updated_at, "snapshot_error": error,
                   "controller_file_timestamp_in_future": clock_skew, "snapshot": snapshot}
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        event = b"id: " + self.instance_id.encode() + b":" + str(sequence).encode() + b"\nevent: status\ndata: " + encoded + b"\n\n"
        with self.condition:
            self.sequence, self.json, self.event = sequence, encoded, event
            self.condition.notify_all()

    def latest(self):
        with self.condition:
            return self.sequence, self.json, self.event


class _StatusServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 16

    def __init__(self, cache, origin, token, stop):
        self.cache, self.origin, self.token, self.stop = cache, origin, token, stop
        self.connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.streams = threading.BoundedSemaphore(MAX_SSE_CLIENTS)
        super().__init__(("127.0.0.1", 0), _StatusHandler)
        self.timeout = .2

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


class _StatusHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SignalClassifierStatus"
    sys_version = ""

    def setup(self):
        self.request.settimeout(2.)
        super().setup()

    def log_message(self, *_):
        pass  # URLs contain a fresh readonly capability, never log it.

    def _headers(self, code, content_type, length=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.headers.get("Origin") == self.server.origin:
            self.send_header("Access-Control-Allow-Origin", self.server.origin)
            self.send_header("Vary", "Origin")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _error(self, code, message):
        raw = json.dumps({"error": message}).encode()
        self._headers(code, "application/json", len(raw))
        self.wfile.write(raw)

    def _authorized(self):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self._error(403, "Host nicht erlaubt")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            self._error(403, "Origin nicht erlaubt")
            return False
        if len(self.path) > 2048:
            self._error(400, "URL zu lang")
            return False
        parts = urlsplit(self.path)
        values = parse_qs(parts.query, max_num_fields=4).get("token", [])
        if len(values) != 1 or not hmac.compare_digest(values[0].encode("utf-8"), self.server.token.encode("ascii")):
            self._error(403, "Ungültige Statusberechtigung")
            return False
        if parts.path not in {"/status", "/events"}:
            self._error(404, "Nicht gefunden")
            return False
        return parts.path

    def do_GET(self):
        try:
            path = self._authorized()
            if not path:
                return
            if path == "/status":
                raw = self.server.cache.latest()[1]
                self._headers(200, "application/json; charset=utf-8", len(raw))
                self.wfile.write(raw)
                return
            if not self.server.streams.acquire(blocking=False):
                self._error(429, "Zu viele Statusstreams")
                return
            try:
                self._headers(200, "text/event-stream; charset=utf-8")
                self.wfile.write(b"retry: 2000\n\n")
                previous = -1
                while not self.server.stop.is_set():
                    sequence, _, event = self.server.cache.latest()
                    if sequence != previous:
                        self.wfile.write(event)
                        self.wfile.flush()
                        previous = sequence
                    with self.server.cache.condition:
                        self.server.cache.condition.wait(timeout=1.)
            finally:
                self.server.streams.release()
                self.close_connection = True
        except (OSError, ValueError):
            self.close_connection = True

    def do_OPTIONS(self):
        try:
            if self._authorized():
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.send_header("Access-Control-Allow-Origin", self.server.origin)
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
        except (OSError, ValueError):
            self.close_connection = True

    def do_POST(self):
        self._error(405, "Statusdienst ist schreibgeschützt")

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def _serve(bootstrap):
    origin = _valid_origin(bootstrap["origin"])
    token = bootstrap["token"]
    if not isinstance(token, str) or len(token) != 64:
        raise ValueError("Ungültige Startberechtigung.")
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    cache = _StatusCache(Path(bootstrap["data_dir"]) / "campaigns" / "status.json")
    reader = threading.Thread(target=cache.read_loop, args=(stop,), name="status-file-reader", daemon=True)
    reader.start()
    cache.tick(force=True)
    with _StatusServer(cache, origin, token, stop) as server:
        print(json.dumps({"port": server.server_port, "pid": os.getpid()}), flush=True)
        while not stop.is_set():
            server.handle_request()
            cache.tick()


class CampaignStatusService:
    """One separate readonly service per application; publish is only file I/O."""
    def __init__(self, data_dir: str | Path, origin="http://127.0.0.1:8090"):
        self.data_dir = Path(data_dir).resolve()
        self.origin = _valid_origin(origin)
        self._lock = threading.Lock()
        self._process = None
        self._discovery = None

    def publish(self, snapshot: dict) -> Path:
        return write_status_snapshot(self.data_dir, snapshot)

    def start(self) -> dict:
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                return dict(self._discovery)
            token = secrets.token_hex(32)
            process = subprocess.Popen([sys.executable, "-m", "signalclassifier.campaign_status"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            try:
                bootstrap = json.dumps({"data_dir": str(self.data_dir), "origin": self.origin, "token": token}).encode() + b"\n"
                if len(bootstrap) > 8192:
                    raise ValueError("Statusdienst-Startkonfiguration zu groß.")
                process.stdin.write(bootstrap)
                process.stdin.close()
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    if not selector.select(timeout=5.):
                        raise RuntimeError("Statusdienst meldet sich nicht innerhalb von fünf Sekunden.")
                raw = process.stdout.readline(4097)
                if not raw or len(raw) > 4096:
                    raise RuntimeError("Statusdienst konnte nicht gestartet werden.")
                ready = json.loads(raw)
                port = ready["port"]
                if type(port) is not int or not 1 <= port <= 65535:
                    raise RuntimeError("Ungültiger Statusdienst-Port.")
                base = f"http://127.0.0.1:{port}"
                self._discovery = {"url": f"{base}/events?token={token}",
                    "snapshot_url": f"{base}/status?token={token}", "token": token,
                    "schema_version": 1, "origin": self.origin}
                self._process = process
                return dict(self._discovery)
            except BaseException:
                self._terminate(process)
                raise

    @staticmethod
    def _terminate(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3.)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1.)
        if process.stdout is not None:
            process.stdout.close()
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()

    def close(self):
        with self._lock:
            if self._process is not None:
                self._terminate(self._process)
                self._process = None
            self._discovery = None


if __name__ == "__main__":
    try:
        raw = sys.stdin.buffer.readline(8193)
        if len(raw) > 8192:
            raise ValueError("Startkonfiguration zu groß.")
        _serve(json.loads(raw))
    except (OSError, ValueError, TypeError, KeyError):
        sys.exit(1)
