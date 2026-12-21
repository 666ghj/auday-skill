#!/usr/bin/env python3
"""Local Auday workflow CLI with native macOS and Windows TLS-PSK transports."""

import argparse
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from progress import muted, report
from platform_utils import is_windows, lock_file, unlock_file, secure_directory
from incremental_sync import body_hash, body_json, bulk_pages, fetch_records
import data_root
import audio_stream
from audio_plan import record_audio_rate, remember_audio, restore_audio_metadata

HERE = Path(__file__).resolve().parent
AUDIO_CHUNK_BYTES = 262144
# Accepted by a phone advertising `largeAudioChunks`. As Base64 it still fits
# one 2 MiB frame.
LARGE_AUDIO_CHUNK_BYTES = 1048576
# The helper opens a fresh connection per request. A snapshot may take minutes
# to build, and a single authenticated reply can take longer than discovery.
LINK_CONNECT_TIMEOUT_SECONDS = 10
LINK_PROCESS_GRACE_SECONDS = 5
DEFAULT_REQUEST_TIMEOUT_SECONDS = LINK_CONNECT_TIMEOUT_SECONDS + LINK_PROCESS_GRACE_SECONDS
SNAPSHOT_REQUEST_TIMEOUT_SECONDS = 60
SNAPSHOT_PREPARATION_LIMIT_SECONDS = 30 * 60
SNAPSHOT_PREPARATION_NOTICE_SECONDS = 30
# Local file publication may run without network traffic for minutes. Only
# negotiated, in-progress work needs an occasional lease-bound update.
LIBRARY_PROGRESS_INTERVAL_SECONDS = 1.5
LIBRARY_PROGRESS_MAX_INTERVAL_SECONDS = 10
LIBRARY_PROGRESS_TIMEOUT_SECONDS = 2
# The phone's own preparation diagnostic is a `stage:code` pair such as
# `projection:duplicate_highlight_record`. A fallback code can embed a Swift
# type name, so the code allows printable ASCII. Anything else is not repeated.
PREPARATION_ERROR_PATTERN = re.compile(r"[A-Za-z]{1,32}:[ -~]{1,160}")
# A batch records these against one asset and continues with the next. Any
# other failure concerns the connection or the snapshot and ends the batch.
ASSET_FAILURES = frozenset((
    "asset_not_in_synced_snapshot", "asset_not_found", "audio_unavailable", "audio_changed",
    "audio_preparation_busy", "audio_hash_mismatch", "audio_chunk_integrity_failed",
    "invalid_prepared_audio", "invalid_prepared_audio_timeline", "invalid_asset_metadata",
    "partial_size_invalid", "request_failed",
))
_profile_locks = {}
_profile_locks_guard = threading.Lock()
_link_binary = None


class SnapshotPreparationFailed(ValueError):
    """The phone could not prepare its snapshot.

    The error stays `snapshot_preparation_failed`; the phone's reason travels
    beside it as `preparationError`, only when it has the expected shape.
    """

    def __init__(self, preparation_error=None):
        super().__init__("snapshot_preparation_failed")
        valid = isinstance(preparation_error, str) and PREPARATION_ERROR_PATTERN.fullmatch(preparation_error)
        self.preparation_error = preparation_error if valid else None


CONNECTION_HINTS = {
    "audio_stream_interrupted": (
        "Bring the Auday access page back to the foreground on iPhone. "
        "Enable access only if it is off, then repeat the download to resume verified files."
    ),
    "snapshot_changed": "The approved phone snapshot is no longer available. Start a new sync to review the current selection.",
    "phone_connection_timed_out": (
        "The connection request timed out. Bring the Auday access page back to the foreground on iPhone. "
        "iOS can pause an idle app even while access is on. If access is still on, leave it on and retry once. "
        "If it is off, enable access and check the current address and port."
        + (" After a Skill update, also check for a macOS Keychain prompt for auday-link. "
           "A timeout alone does not require a new phone password." if sys.platform == "darwin" else "")
    ),
    "phone_response_timed_out": (
        "The secure connection succeeded, but the phone did not finish replying to the snapshot request in time. "
        "Bring the Auday access page to the foreground and check status --live before retrying. "
        "The phone may have finished preparing the snapshot."
    ),
    "phone_unreachable": (
        "Bring the Auday access page back to the foreground on iPhone. "
        "Check Wi-Fi and the current address and port. Enable access only if it is off."
    ),
    "phone_authentication_failed": "The secure handshake failed. Check the selected phone and password. Pair again if the password changed.",
    "local_network_permission_denied": "Allow Local Network access for the desktop app or helper, then try discovery again.",
    "local_network_discovery_failed": "Discovery failed. Check Local Network access, or use the address and port shown on the phone.",
    "phone_service_not_found_keep_connection_page_open": "Keep access on in the foreground. If discovery is blocked, use the current address and port.",
    "authentication_or_connection_failed": "Check access and network reachability first, then verify the phone and saved pairing.",
    "awaiting_phone_or_wrong_password": "Check the current address and port before changing your pairing.",
    "reconnect_requires_synced_phone": "No previously synced phone to verify. Pair locally with the current address and port.",
    "snapshot_preparation_timed_out": "The phone was still preparing after 30 minutes. Check its status before retrying.",
}


def error_payload(error):
    """The JSON a failed command prints."""
    code = str(error)
    payload = {"ok": False, "error": code}
    if code in CONNECTION_HINTS:
        payload["hint"] = CONNECTION_HINTS[code]
    preparation_error = getattr(error, "preparation_error", None)
    if preparation_error:
        payload["preparationError"] = preparation_error
    return payload


class ProfileOperationLock:
    """Serialize a profile's writers across processes and allow nested operations."""

    def __init__(self, root):
        self.path = root / "operation.lock"
        self.process_id = os.getpid()
        self.thread_lock = threading.RLock()
        self.depth = 0
        self.stream = None

    def __enter__(self):
        if os.getpid() != self.process_id:
            raise RuntimeError("inherited_client: create a new Auday client after fork")
        if not self.thread_lock.acquire(blocking=False):
            report("Waiting for another operation on this local library", force=True)
            self.thread_lock.acquire()
        try:
            if self.depth == 0:
                self.stream = self.path.open("a+b")
                os.chmod(self.path, 0o600)
                try:
                    lock_file(self.stream, blocking=False)
                except BlockingIOError:
                    report("Waiting for another operation on this local library", force=True)
                    lock_file(self.stream)
            self.depth += 1
            return self
        except BaseException:
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            self.thread_lock.release()
            raise

    def __exit__(self, *_):
        try:
            self.depth -= 1
            if self.depth == 0:
                try:
                    unlock_file(self.stream)
                finally:
                    self.stream.close()
                    self.stream = None
        finally:
            self.thread_lock.release()


def profile_operation_lock(root):
    # Every Auday instance for a canonical profile shares the same thread lock.
    # A lock file alone does not safely express nested operations in one process.
    root = Path(root).resolve()
    with _profile_locks_guard:
        if root not in _profile_locks:
            _profile_locks[root] = ProfileOperationLock(root)
        return _profile_locks[root]


def reset_profile_locks_after_fork():
    global _profile_locks, _profile_locks_guard
    for lock in _profile_locks.values():
        if lock.stream is not None:
            # Close the inherited descriptor without unlocking the parent's
            # shared open-file description. Child workers create their own DB.
            lock.stream.close()
    _profile_locks = {}
    _profile_locks_guard = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset_profile_locks_after_fork)


def now():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def dump(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False))


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, allow_nan=False)
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def valid_lease_token(token):
    try:
        return isinstance(token, str) and str(uuid.UUID(token)) == token.lower()
    except ValueError:
        return False


class LinkSession:
    """One link process answers a command's sequential phone requests.

    A recording is transferred as many small requests. Starting the link for
    each one repeated its start-up, the saved-secret lookup and, on Windows,
    phone discovery; that fixed cost exceeded the transfer itself.
    """

    def __init__(self, command):
        self.process = subprocess.Popen(
            command + ["session"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        )
        self.replies = queue.Queue()
        self.turn = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                self.replies.put(line)
        except (OSError, ValueError):
            pass
        self.replies.put(None)

    def request(self, config, timeout):
        """Return the reply line, or None once the process cannot answer."""
        # Replies carry no identifier: one request is outstanding at a time.
        with self.turn:
            try:
                self.process.stdin.write(json.dumps(config) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError):
                return None
            try:
                return self.replies.get(timeout=timeout)
            except queue.Empty:
                raise subprocess.TimeoutExpired(self.process.args, timeout) from None

    def close(self, wait=1):
        """End an idle session at end of input; `wait=0` stops a busy one."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()


class Auday:
    def __init__(self, home=None, profile="default", transport=None):
        if home is None:
            home = data_root.resolve_home()[0]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", profile):
            raise ValueError("invalid_profile_name")
        self.root = Path(home).expanduser().resolve() / profile
        secure_directory(self.root)
        self.operation_lock = profile_operation_lock(self.root)
        self.profile = profile
        self.transport = transport
        self.link = None
        self.small_audio_chunks = False
        self.snapshot_lease = None
        self.keychain_account = (
            "profile-" + hashlib.sha256(str(self.root).encode()).hexdigest()[:32]
        )
        self.db = sqlite3.connect(self.root / "library.sqlite")
        os.chmod(self.root / "library.sqlite", 0o600)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, kind TEXT, text TEXT, date TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY, body TEXT);
            CREATE TABLE IF NOT EXISTS audio_fingerprints(
                recording TEXT PRIMARY KEY, sha256 TEXT NOT NULL, body_sha256 TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS record_fingerprints(
                id TEXT PRIMARY KEY, wire_sha256 TEXT, wire_size INTEGER, body_sha256 TEXT NOT NULL
            );
        """)

    def close(self):
        self.close_link()
        self.db.close()

    def close_link(self, wait=1):
        if self.link is not None:
            self.link.close(wait)
            self.link = None

    def metadata(self):
        return {
            k: json.loads(v)
            for k, v in self.db.execute("SELECT key,value FROM metadata")
        }

    def config(self):
        path = self.root / "connection.json"
        if not path.exists():
            raise ValueError("not_paired: run pair in a local terminal")
        return json.loads(path.read_text(encoding="utf-8"))

    def reconnect(self, destination):
        """Probe a proposed endpoint with the OS credential before changing any pairing metadata."""
        with self.operation_lock:
            self.config()  # A new library still needs interactive pairing.
            if not self.metadata().get("sourceDeviceID"):
                raise ValueError("reconnect_requires_synced_phone")
            # Only endpoint fields may enter a new connection file.
            config = {"peerToPeer": destination.get("peerToPeer") is True}
            if destination.get("service"):
                config["service"] = destination["service"]
            else:
                host, port = destination.get("host"), destination.get("port")
                if not isinstance(host, str) or not host or type(port) is not int or not 0 < port < 65536:
                    raise ValueError("missing_endpoint")
                config.update(host=host, port=port)
            status = self.request({"op": "status"}, destination=config)
            if status.get("schemaVersion") != 1 or status.get("access") not in (
                "text-only-read-only", "text-and-audio-read-only"
            ):
                raise ValueError("unsupported_protocol_or_access_scope")
            atomic_json(self.root / "connection.json", config)
            return {"ok": True, "status": "reconnected", "access": status["access"]}

    def request(self, payload, timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS, *, destination=None, connect_timeout=None):
        if self.snapshot_lease and payload.get("op") in (
            "list", "assets", "read", "recordChunk", "prepareAudio", "audio",
            "recordManifest", "readRecords",
        ):
            if payload.get("snapshot") != self.snapshot_lease["snapshot"]:
                raise ValueError("snapshot_changed")
            payload = {**payload, "lease": self.snapshot_lease["lease"]}
            if payload["op"] in ("list", "assets", "readRecords", "recordManifest", "recordChunk"):
                try:
                    return self._request_once(payload, timeout, destination, connect_timeout)
                except ValueError as error:
                    if (str(error) not in ("connection_closed", "phone_unreachable")
                            or destination is not None or not self.confirm_resume(payload["snapshot"])):
                        raise
                    report("Reconnected to the same snapshot. Retrying the interrupted page", force=True)
        return self._request_once(payload, timeout, destination, connect_timeout)

    def confirm_resume(self, snapshot, *, audio=False):
        """One short probe per lease. Never prepare or acquire a replacement snapshot here."""
        active = self.snapshot_lease
        if active is None or active["snapshot"] != snapshot or active.get("retried"):
            return False
        active["retried"] = True
        try:
            reply = self.request({"op": "status", "lease": active["lease"], "snapshot": snapshot}, timeout=4)
        except (ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            return False
        return (reply.get("snapshot") == snapshot and reply.get("lease") == active["lease"]
                and reply.get("schemaVersion") == 1 and reply.get("snapshotState") == "ready"
                and reply.get("access") in ("text-only-read-only", "text-and-audio-read-only")
                and (not audio or reply["access"] == "text-and-audio-read-only"))

    def _request_once(self, payload, timeout, destination, connect_timeout):
        if self.transport:
            result = self.transport(payload)
        else:
            config = dict(self.config() if destination is None else destination)
            link_timeout = min(timeout, max(1, timeout - LINK_PROCESS_GRACE_SECONDS))
            config.update(profile=self.keychain_account, request=payload, timeout=link_timeout)
            if connect_timeout is not None:
                # Local helper option only. Never add timing fields to the phone request.
                config["connectTimeout"] = min(connect_timeout, link_timeout)
            if self.link is None:
                self.link = LinkSession(bridge_command())
            try:
                reply = self.link.request(config, timeout)
            except subprocess.TimeoutExpired:
                # Its late answer must not be read as the next request's reply.
                self.close_link(wait=0)
                raise ValueError("phone_connection_timed_out") from None
            try:
                result = json.loads(reply)
            except (ValueError, TypeError):
                self.close_link(wait=0)
                raise ValueError("connection_failed") from None
        if not isinstance(result, dict):
            raise ValueError("invalid_response_object")
        if not result.get("ok"):
            raise ValueError(result.get("error", "request_failed"))
        expected = self.metadata().get("sourceDeviceID")
        if expected and result.get("sourceDeviceID") != expected:
            raise ValueError("source_device_changed: use a new profile")
        return result

    @contextmanager
    def snapshot_access(self, snapshot, capabilities, *, prepare_if_needed=False,
                        prepared_lease=None, text_sync=False, preview=False, audio_feedback=None, job=None):
        if self.snapshot_lease is not None:
            if self.snapshot_lease["snapshot"] != snapshot:
                raise ValueError("snapshot_changed")
            yield
            return
        if (
            prepared_lease is None and prepare_if_needed
            and capabilities.get("snapshotLeases") is not True
        ):
            # A phone may have been upgraded since this catalogue was cached.
            # Discover leases before beginning any uncached audio operation so
            # newly supported protection covers preparation and every chunk.
            status = self.request({"op": "status"})
            if status.get("access") != "text-and-audio-read-only":
                raise ValueError("audio_access_denied")
            capabilities = status.get("capabilities", {})
            if not isinstance(capabilities, dict):
                raise ValueError("invalid_capabilities")
        if prepared_lease is None and capabilities.get("snapshotLeases") is not True:
            yield
            return
        progress_capabilities = capabilities
        if prepared_lease is not None:
            reply = {"snapshot": snapshot, "lease": prepared_lease}
        else:
            request = {"op": "acquireSnapshot", "snapshot": snapshot}
            try:
                reply = self.request(request)
            except ValueError as error:
                if str(error) != "snapshot_not_ready" or not prepare_if_needed:
                    raise
                status = self.prepared_status()
                failure = (
                    "audio_access_denied" if status.get("access") != "text-and-audio-read-only"
                    else "snapshot_changed" if status.get("snapshot") != snapshot else None
                )
                if failure:
                    if status.get("lease") is not None:
                        self.release_snapshot_lease(status["lease"])
                    raise ValueError(failure) from None
                # A lease acquired during preparation already protects this
                # generation, including the interval before its first page.
                progress_capabilities = status.get("capabilities", {})
                reply = status if status.get("lease") is not None else self.request(request)
        token = reply.get("lease")
        if not valid_lease_token(token):
            raise ValueError("invalid_snapshot_lease")
        feedback = text_sync and capabilities.get("syncFeedback") is True
        saved = False
        try:
            if reply.get("snapshot") != snapshot:
                raise ValueError("invalid_snapshot_lease")
            self.snapshot_lease = {
                "snapshot": snapshot, "lease": token, "job": job,
                "reportsProgress": (
                    isinstance(progress_capabilities, dict)
                    and progress_capabilities.get("snapshotLeases") is True
                    and progress_capabilities.get("syncProgressV1") is True
                ),
            }
            yield
            saved = True  # The text transaction committed. Markdown publication is separate.
        finally:
            deferred = text_sync and saved and self.snapshot_lease["reportsProgress"]
            self.snapshot_lease = None
            outcome = ("textSaved" if saved else "textFailed") if feedback else None
            if capabilities.get("audioFeedbackV1") is True:
                if preview:
                    outcome = "preview"
                elif audio_feedback is not None:
                    outcome = audio_feedback.get("outcome", "audioFailed")
            if job is not None:
                # One receipt for the approved work. Nested text and audio
                # operations must never publish intermediate save outcomes.
                outcome = job.get("result", "textFailed")
                deferred = True
            self.release_snapshot_lease(
                token, outcome, timeout=LIBRARY_PROGRESS_TIMEOUT_SECONDS if deferred else None,
            )

    def release_snapshot_lease(self, token, outcome=None, *, timeout=None):
        try:
            # Pending preparation may not have a snapshot identity yet.
            request = {"op": "releaseSnapshot", "lease": token}
            if outcome is not None:
                request["syncResult"] = outcome
            if timeout is None:
                self.request(request)
            else:
                self.request(request, timeout=timeout)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            report("Snapshot access finished; the phone will expire its temporary lease")

    def sync(self, mode="incremental", *, prepared=None, asset_rows=None, download=None):
        if mode not in ("incremental", "full"):
            raise ValueError("invalid_sync_mode")
        with self.operation_lock:
            started = time.perf_counter()
            report("Checking phone status", force=True)
            status = self.prepared_status() if prepared is None else prepared
            prepared_at = time.perf_counter()
            capabilities = status.get("capabilities", {})
            with ExitStack() as transfer:
                transfer.enter_context(self.snapshot_access(
                    status.get("snapshot"),
                    capabilities if isinstance(capabilities, dict) else {},
                    prepared_lease=status.get("lease"), text_sync=True,
                ))
                result = (self._sync(status, mode) if asset_rows is None
                          else self._sync(status, mode, asset_rows=asset_rows))
                lease = self.snapshot_lease
                if lease and lease.get("job") is not None:
                    # Cancellation from here on can no longer undo SQLite.
                    lease["job"]["result"] = "incomplete"
                if lease and lease["reportsProgress"]:
                    progress, publishing = self._library_progress(lease)
                else:
                    transfer.close()  # Preserve the original release order for older phones.
                    progress, publishing = report, None
                transferred_at = time.perf_counter()
                try:
                    result["library"] = self.library(progress=progress, publishing=publishing, download=download)
                    result["libraryStatus"] = "ready"
                except (OSError, ValueError, sqlite3.Error) as error:
                    report("Text sync saved; local file library needs an offline refresh", force=True)
                    result["libraryStatus"] = "failed"
                    result["libraryError"] = type(error).__name__
                finally:
                    # The database committed before publication. Even an interruption
                    # while writing Markdown must not signal a failed text transfer.
                    library_seconds = time.perf_counter() - transferred_at
                    transfer.close()
            result["timings"] = {
                "prepareSeconds": round(prepared_at - started, 3),
                "transferAndCommitSeconds": round(time.perf_counter() - prepared_at - library_seconds, 3),
                "librarySeconds": round(library_seconds, 3),
            }
            library = result.get("library", {})
            if "overlapSeconds" in library:
                result["timings"]["overlapSeconds"] = round(library.pop("overlapSeconds"), 3)
                # Time spent waiting for the other operation after the last
                # file was written belongs to audio alone.
                result["timings"]["librarySeconds"] = round(max(0, library_seconds - library.pop("audioWait")), 3)
            last_sync = {key: result[key] for key in (
                "requestedMode", "effectiveMode", "fallbackReason", "downloadedRecords",
                "reusedRecords", "changedRecords", "deletedRecords", "libraryStatus", "timings",
                "syncedAt", "snapshot",
            )}
            try:
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("lastSync", json.dumps(last_sync)))
                result["syncReportSaved"] = True
            except sqlite3.Error:
                # Disk exhaustion during file publication must not turn the
                # already committed source sync into an apparent transfer failure.
                result["syncReportSaved"] = False
                report("Text sync saved; its final summary could not be recorded", force=True)
            result["lastSync"] = last_sync
            # A prepared sync belongs to sync_workflow, which may still have
            # audio to fetch after publishing the readable library.
            if prepared is None and result["libraryStatus"] == "ready":
                report("Synchronization complete", force=True)
            return result

    def _library_progress(self, lease):
        next_update = time.monotonic() + LIBRARY_PROGRESS_INTERVAL_SECONDS

        def update(hint):
            nonlocal next_update
            if next_update is None:
                return
            started = time.monotonic()
            if started < next_update:
                return
            # Best effort only. A single timeout or invalid reply disables the
            # relay for this sync without interrupting local file publication.
            next_update = None
            try:
                reply = self.request({
                    "op": "status", "snapshot": lease["snapshot"], "lease": lease["lease"],
                    "syncProgress": hint,
                }, timeout=LIBRARY_PROGRESS_TIMEOUT_SECONDS)
            except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
                return
            if reply.get("snapshot") == lease["snapshot"]:
                # Limit the time spent on status delivery on slow links.
                now = time.monotonic()
                interval = max(LIBRARY_PROGRESS_INTERVAL_SECONDS, 10 * (now - started))
                next_update = now + min(LIBRARY_PROGRESS_MAX_INTERVAL_SECONDS, interval)

        def records(stage, completed=None, total=None, unit=None, force=False):
            report(stage, completed, total, unit, force=force)
            if (unit == "records" and type(completed) is int and type(total) is int
                    and 0 < completed < total):
                update({"completed": completed, "total": total})

        def publishing(completed=None, total=None):
            hint = {"phase": "publishing"}
            if lease.get("job") is not None and completed is not None and 0 < completed < total:
                hint.update(completed=completed, total=total)
            update(hint)

        return records, publishing

    def library(self, language=None, *, progress=None, publishing=None, download=None):
        from managed_library import maintain_library
        with self.operation_lock:
            return maintain_library(
                self.root / "library.sqlite", self.root / "library", language=language,
                progress=progress or report, publishing=publishing, download=download,
            )

    @staticmethod
    def validate_status(status):
        snapshot = status.get("snapshot")
        if (
            not isinstance(status.get("sourceDeviceID"), str)
            or not status["sourceDeviceID"]
        ):
            raise ValueError("invalid_source_identity")
        if status.get("schemaVersion") != 1 or status.get("access") not in (
            "text-only-read-only",
            "text-and-audio-read-only",
        ):
            raise ValueError("unsupported_protocol_or_access_scope")
        if not isinstance(snapshot, str) or not re.fullmatch("[0-9a-f]{64}", snapshot):
            raise ValueError("invalid_snapshot_identity")
        if any(
            type(status.get(key)) is not int or not 0 <= status[key] <= 1000000
            for key in ("recordCount", "assetCount")
        ):
            raise ValueError("invalid_snapshot_counts")
        if status["access"] == "text-only-read-only" and status["assetCount"] != 0:
            raise ValueError("text_scope_contains_audio")
        capabilities = status.get("capabilities", {})
        if not isinstance(capabilities, dict):
            raise ValueError("invalid_capabilities")
        if type(status.get("snapshotCurrent", False)) is not bool:
            raise ValueError("invalid_snapshot_freshness")

    def _sync(self, status, mode="incremental", *, asset_rows=None):
        self.validate_status(status)
        return self._sync_snapshot(status, mode, asset_rows=asset_rows)

    @staticmethod
    def validate_assets(asset_rows, capabilities):
        for row in asset_rows:
            if row.get("preparation") == "on-demand":
                if capabilities.get("onDemandAudio") is not True or not re.fullmatch(
                    "[0-9a-f]{64}", str(row.get("contentRevision", ""))
                ):
                    raise ValueError("invalid_on_demand_asset")
                continue
            if (
                type(row.get("size")) is not int
                or row["size"] < 0
                or not re.fullmatch("[0-9a-f]{64}", str(row.get("sha256", "")))
            ):
                raise ValueError("invalid_asset_metadata")

    def fetch_assets(self, status, *, preview=False):
        """Fetch metadata only, bound to the exact snapshot being offered."""
        self.validate_status(status)
        preview = preview and status.get("capabilities", {}).get("audioFeedbackV1") is True
        total = status["assetCount"]
        bulk = bulk_pages(self, status)
        rows = []
        if total:
            report("Checking the audio catalogue", 0, total, "assets", force=True)
        while len(rows) < total:
            request = {"op": "assets", "offset": len(rows), "snapshot": status["snapshot"]}
            if preview:
                request["syncResult"] = "preview"
            if bulk:
                request["bulk"] = True
            reply = self.request(request)
            if reply.get("snapshot") != status["snapshot"] or reply.get("sourceDeviceID") != status["sourceDeviceID"]:
                raise ValueError("snapshot_changed")
            page = reply.get("assets")
            if not isinstance(page, list) or not 0 < len(page) <= (400 if bulk else 100) or len(rows) + len(page) > total:
                raise ValueError("invalid_page")
            rows.extend(page)
            report("Checking the audio catalogue", len(rows), total, "assets")
            offset = reply.get("nextOffset")
            if offset is None:
                break
            if type(offset) is not int or offset != len(rows) or offset >= total:
                raise ValueError("invalid_cursor")
        if len(rows) != total:
            raise ValueError("incomplete_snapshot")
        if (any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] for row in rows)
                or len({row["id"] for row in rows}) != len(rows)):
            raise ValueError("duplicate_or_missing_id")
        self.validate_assets(rows, status.get("capabilities", {}))
        restore_audio_metadata(self, status, rows)
        return rows

    def _cached_assets(self):
        result = {}
        for identity, body in self.db.execute("SELECT id,body FROM assets"):
            try:
                asset = json.loads(body)
            except (TypeError, ValueError, RecursionError):
                continue
            if isinstance(asset, dict) and asset.get("id") == identity:
                result[identity] = asset
        return result

    def _sync_snapshot(self, status, mode="incremental", *, asset_rows=None):
        snapshot = status["snapshot"]
        capabilities = status.get("capabilities", {})
        previous = self.metadata()
        old_assets = self._cached_assets()
        catalogue_intact = (len(old_assets) == status["assetCount"]
                            and self.db.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == len(old_assets))
        if asset_rows is not None:
            # A correct row count alone cannot prove that the approved catalogue
            # is the one the later audio batch will read from SQLite.
            catalogue_intact = catalogue_intact and all(
                row["id"] in old_assets and all(old_assets[row["id"]].get(k) == v for k, v in row.items())
                for row in asset_rows
            )
        incremental = capabilities.get("incrementalRecords") is True
        mode_result = {
            "requestedMode": mode,
            "effectiveMode": mode if incremental else "full",
            "fallbackReason": "phone_does_not_support_incremental_records"
            if mode == "incremental" and not incremental else None,
        }
        if mode_result["fallbackReason"]:
            report("This phone requires full text transfer when its snapshot changes")
        if (
            mode != "full"
            and previous.get("snapshot") == snapshot
            and previous.get("recordCount") == status["recordCount"]
            and previous.get("assetCount") == status["assetCount"]
            and previous.get("access") == status["access"]
            and self.cached_records_intact(status["recordCount"])
            and catalogue_intact
        ):
            source_freshness = self.final_source_freshness(status)
            with self.db:
                self.db.executemany(
                    "INSERT OR REPLACE INTO metadata VALUES(?,?)",
                    [(key, json.dumps(value)) for key, value in {
                        "syncedAt": now(), "capabilities": capabilities, **source_freshness
                    }.items()],
                )
            report("Snapshot unchanged; reusing cached records")
            return {
                **self.metadata(),
                **mode_result,
                "changedRecords": 0,
                "downloadedRecords": 0,
                "reusedRecords": status["recordCount"],
                "deletedRecords": 0,
                "audioDownloaded": False,
            }
        catalogue_ready = asset_rows is not None
        record_rows, staged_records = [], []
        if not catalogue_ready:
            asset_rows = []
        fingerprints = {}
        downloaded, reused = status["recordCount"], 0
        if incremental:
            record_rows, fingerprints, downloaded, reused = fetch_records(self, status, mode, staged_records)
        for op, field, destination in [
            ("list", "records", record_rows),
            ("assets", "assets", asset_rows),
        ]:
            if (op == "list" and incremental) or (op == "assets" and catalogue_ready):
                continue
            offset = 0
            total = status["recordCount" if op == "list" else "assetCount"]
            stage = "Receiving text records" if op == "list" else "Receiving audio catalog"
            report(stage, 0, total, "records" if op == "list" else "assets")
            while True:
                request = {
                    "op": op, "offset": offset, "snapshot": snapshot,
                    "allowRecordChunks": capabilities.get("chunkedRecords") is True,
                }
                if op == "assets" and bulk_pages(self, status):
                    request["bulk"] = True
                reply = self.request(request)
                if reply["snapshot"] != snapshot:
                    raise ValueError("snapshot_changed")
                rows = reply[field]
                if not isinstance(rows, list) or len(rows) > (400 if request.get("bulk") else 100):
                    raise ValueError("invalid_page")
                if op == "list":
                    rows = [self.complete_record(row, snapshot, capabilities, staged_records) for row in rows]
                destination.extend(rows)
                report(stage, len(destination), total, "records" if op == "list" else "assets")
                if len(destination) > 1000000:
                    raise ValueError("library_too_large")
                next_offset = reply.get("nextOffset")
                if next_offset is None:
                    break
                if next_offset != offset + len(rows) or next_offset <= offset:
                    raise ValueError("invalid_cursor")
                offset = next_offset
        report("Validating synchronized snapshot")
        if (
            len(record_rows) != status["recordCount"]
            or len(asset_rows) != status["assetCount"]
        ):
            raise ValueError("incomplete_snapshot")
        for rows in (record_rows, asset_rows):
            if any(not isinstance(r, dict) for r in rows):
                raise ValueError("invalid_record_type")
            if any(
                not isinstance(r.get("id"), str) or not r["id"] for r in rows
            ) or len({r["id"] for r in rows}) != len(rows):
                raise ValueError("duplicate_or_missing_id")
        for row in record_rows:
            if row.get("kind") not in (
                "transcript",
                "highlight",
                "summary",
                "reflection",
                "memory",
            ):
                raise ValueError("invalid_record_kind")
            if status["access"] == "text-only-read-only" and (
                "audioAssetID" in row or "audioAssetIDs" in row
            ):
                raise ValueError("text_scope_contains_audio_reference")
        self.validate_assets(asset_rows, capabilities)
        if not catalogue_ready:
            restore_audio_metadata(self, status, asset_rows)
        # Commit only after the full manifest/projection and all bodies verify.
        # Remove stale query rows, never downloaded files or user-created work.
        before_rows = {row[0]: row for row in self.db.execute("SELECT id,kind,text,date,body FROM records")}
        before = {identity: row[4] for identity, row in before_rows.items()}
        bodies = {row["id"]: body_json(row) for row in record_rows}
        changed = sum(before.get(identity) != body for identity, body in bodies.items())
        deleted = set(before) - set(bodies)
        if not incremental:
            fingerprints = {identity: (None, None, body_hash(body)) for identity, body in bodies.items()}
        source_freshness = self.final_source_freshness(status)
        meta = {
            "sourceDeviceID": status["sourceDeviceID"],
            "snapshot": snapshot,
            "syncedAt": now(),
            "access": status["access"],
            "recordCount": len(record_rows),
            "assetCount": len(asset_rows),
            "capabilities": capabilities,
            **source_freshness,
        }
        asset_rows = [
            {**old_assets[row["id"]], **row}
            if row.get("preparation") == "on-demand"
            and row["id"] in old_assets
            and old_assets[row["id"]].get("contentRevision") == row["contentRevision"]
            else row
            for row in asset_rows
        ]
        report("Saving local library")
        with self.db:
            # Scope changes and the active catalogue commit atomically.
            if status["access"] == "text-and-audio-read-only":
                self.db.execute("DELETE FROM audio_fingerprints")
            elif (previous.get("access") == "text-and-audio-read-only"
                  and previous.get("sourceDeviceID") == status["sourceDeviceID"]):
                remember_audio(self.db, status["sourceDeviceID"], old_assets.values())
            self.db.executemany("DELETE FROM records WHERE id=?", [(identity,) for identity in deleted])
            self.db.execute("DELETE FROM record_fingerprints WHERE id NOT IN (SELECT id FROM records)")
            for row in record_rows:
                body = bodies[row["id"]]
                projection = self.record_projection(row, body)
                if before_rows.get(row["id"]) == projection:
                    continue
                self.db.execute(
                    "INSERT OR REPLACE INTO records VALUES(?,?,?,?,?)",
                    projection,
                )
            self.db.executemany(
                "INSERT INTO record_fingerprints VALUES(?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET wire_sha256=excluded.wire_sha256, "
                "wire_size=excluded.wire_size, body_sha256=excluded.body_sha256 "
                "WHERE wire_sha256 IS NOT excluded.wire_sha256 OR wire_size IS NOT excluded.wire_size "
                "OR body_sha256 IS NOT excluded.body_sha256",
                [(identity, *fingerprint) for identity, fingerprint in fingerprints.items()],
            )
            asset_ids = {row["id"] for row in asset_rows}
            existing_ids = {row[0] for row in self.db.execute("SELECT id FROM assets")}
            self.db.executemany("DELETE FROM assets WHERE id=?", [(identity,) for identity in existing_ids - asset_ids])
            self.db.executemany(
                "INSERT OR REPLACE INTO assets VALUES(?,?)",
                [(r["id"], json.dumps(r, ensure_ascii=False)) for r in asset_rows if old_assets.get(r["id"]) != r],
            )
            self.db.executemany(
                "INSERT OR REPLACE INTO metadata VALUES(?,?)",
                [(k, json.dumps(v)) for k, v in meta.items()],
            )
        for path in staged_records:
            path.unlink(missing_ok=True)
        report("Text snapshot saved")
        return {
            **meta, **mode_result, "changedRecords": changed, "downloadedRecords": downloaded,
            "reusedRecords": reused, "deletedRecords": len(deleted), "audioDownloaded": False,
        }

    def cached_records_intact(self, count):
        rows = self.db.execute(
            "SELECT records.id,records.kind,records.text,records.date,records.body,record_fingerprints.body_sha256 FROM records "
            "LEFT JOIN record_fingerprints ON records.id=record_fingerprints.id"
        ).fetchall()
        if len(rows) != count:
            return False
        for row in rows:
            body, digest = row[4], row[5]
            if not isinstance(body, str) or body_hash(body) != digest:
                return False
            try:
                if self.record_projection(json.loads(body), body) != row[:5]:
                    return False
            except (ValueError, TypeError, KeyError, AttributeError):
                return False
        return True

    @staticmethod
    def record_projection(record, body):
        return (
            record["id"], record["kind"],
            str(record.get("text", "")) + " " + str(record.get("title", "")),
            record.get("start", ""), body,
        )

    def final_source_freshness(self, captured):
        """Observe freshness without replacing or restarting this fixed snapshot."""
        result = {
            "sourceSnapshotAt": captured.get("snapshotCapturedAt"),
            "sourceSnapshotCurrent": False,
        }
        try:
            latest = self.request({"op": "status"})
        except (ValueError, OSError, subprocess.TimeoutExpired):
            report("Source freshness unavailable; keeping the verified snapshot")
            return result
        result["sourceSnapshotCurrent"] = (
            latest.get("snapshot") == captured["snapshot"]
            and latest.get("sourceDeviceID") == captured["sourceDeviceID"]
            and latest.get("access") == captured["access"]
            and latest.get("snapshotCurrent") is True
        )
        if not result["sourceSnapshotCurrent"]:
            report("Keeping this snapshot; newer phone data can be included in the next sync")
        return result

    def prepared_status(self):
        status = self.request({"op": "status"})
        capabilities = status.get("capabilities", {})
        if not isinstance(capabilities, dict):
            raise ValueError("invalid_capabilities")
        if capabilities.get("onDemandSnapshot") is not True:
            return status  # Compatible with already-prepared older companions.
        # One explicit attempt per sync. Polling does not restart a failed job
        # or chase each new recording publication indefinitely.
        started = time.monotonic()
        deadline = started + SNAPSHOT_PREPARATION_LIMIT_SECONDS
        next_notice = started + SNAPSHOT_PREPARATION_NOTICE_SECONDS

        def preparation_request(payload, now):
            remaining = deadline - now
            if remaining <= 0:
                raise ValueError("snapshot_preparation_timed_out")
            # Only prepare and its polls get the longer reply budget. A timeout
            # never reissues prepareSnapshot or switches to a different lease.
            timeout = min(remaining, SNAPSHOT_REQUEST_TIMEOUT_SECONDS + LINK_PROCESS_GRACE_SECONDS)
            return self.request(payload, timeout=timeout, connect_timeout=LINK_CONNECT_TIMEOUT_SECONDS)

        interval = 0.25
        report("Preparing text snapshot on phone")
        request = {"op": "prepareSnapshot", "retry": True}
        if capabilities.get("snapshotLeases") is True:
            request["useSnapshotLease"] = True
        token = None
        handed_off = False
        try:
            status = preparation_request(request, started)
            if request.get("useSnapshotLease") is True:
                token = status.get("lease")
                if not valid_lease_token(token):
                    token = None
                    raise ValueError("invalid_snapshot_lease")
            while True:
                now = time.monotonic()
                if now >= deadline:
                    raise ValueError("snapshot_preparation_timed_out")
                if status.get("snapshotState") != "preparing":
                    break
                if now >= next_notice:
                    report("Still preparing text snapshot on phone. Follow its background sync notice or keep the page visible", force=True)
                    next_notice = now + SNAPSHOT_PREPARATION_NOTICE_SECONDS
                time.sleep(min(interval, deadline - now))
                # Quick snapshots stay responsive; a build lasting minutes is
                # polled once a second instead of opening four connections a second.
                interval = min(1.0, interval * 2)
                poll = {"op": "status"}
                if token is not None:
                    poll["lease"] = token
                status = preparation_request(poll, time.monotonic())
            if status.get("snapshotState") == "failed":
                raise SnapshotPreparationFailed(status.get("preparationError"))
            if status.get("snapshotState") != "ready":
                raise ValueError("snapshot_not_ready")
            if token is not None:
                status = {**status, "lease": token}
            report("Text snapshot ready")
            handed_off = True
            return status
        except ValueError as error:
            if (str(error) in ("phone_connection_timed_out", "phone_response_timed_out")
                    and time.monotonic() >= deadline):
                raise ValueError("snapshot_preparation_timed_out") from None
            raise
        finally:
            if token is not None and not handed_off:
                self.release_snapshot_lease(token)

    def complete_record(self, row, snapshot, capabilities, staged_records):
        if not isinstance(row, dict) or "recordTransfer" not in row:
            return row
        transfer = row["recordTransfer"]
        if (
            capabilities.get("chunkedRecords") is not True
            or not isinstance(row.get("id"), str) or not row["id"]
            or not isinstance(transfer, dict)
            or transfer.get("encoding") != "json-utf8"
            or type(transfer.get("size")) is not int
            # A separate parser/resource bound, not the 2 MiB wire-frame limit.
            or not 0 < transfer["size"] <= 128 * 1024 * 1024
            or not isinstance(transfer.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", transfer["sha256"])
        ):
            raise ValueError("invalid_record_transfer")
        size, digest = transfer["size"], transfer["sha256"]
        directory = self.root / "record-staging"
        directory.mkdir(mode=0o700, exist_ok=True)
        partial = directory / (digest + ".partial")
        offset = partial.stat().st_size if partial.exists() else 0
        if offset > size:
            raise ValueError("invalid_record_partial_size")
        report("Downloading large text record", offset, size, "bytes", force=True)
        with partial.open("ab") as output:
            os.chmod(partial, 0o600)
            while offset < size:
                length = min(262144, size - offset)
                reply = self.request({
                    "op": "recordChunk", "id": row["id"], "snapshot": snapshot,
                    "offset": offset, "length": length,
                })
                if (
                    reply.get("snapshot") != snapshot or reply.get("id") != row["id"]
                    or type(reply.get("offset")) is not int or reply["offset"] != offset
                    or type(reply.get("size")) is not int or reply["size"] != size
                    or reply.get("sha256") != digest
                ):
                    raise ValueError("record_chunk_metadata_mismatch")
                try:
                    data = base64.b64decode(reply["data"], validate=True)
                except (KeyError, ValueError, TypeError):
                    raise ValueError("invalid_record_chunk") from None
                if len(data) != length or hashlib.sha256(data).hexdigest() != reply.get("chunkSHA256"):
                    raise ValueError("record_chunk_hash_mismatch")
                output.write(data)
                offset += len(data)
                report("Downloading large text record", offset, size, "bytes")
        report("Verifying large text record")
        if sha(partial) != digest:
            partial.replace(directory / (digest + ".corrupt"))
            raise ValueError("record_hash_mismatch")
        with partial.open(encoding="utf-8") as source:
            complete = json.load(source)
        if not isinstance(complete, dict) or complete.get("id") != row["id"] or "recordTransfer" in complete:
            raise ValueError("record_identity_mismatch")
        staged_records.append(partial)
        report("Large text record verified")
        return complete

    def search(self, query="", kind=None, date=None, limit=20, offset=0):
        if not 1 <= limit <= 100:
            raise ValueError("limit_must_be_1_to_100")
        if not 0 <= offset <= 1000000:
            raise ValueError("invalid_offset")
        report("Searching cached text", force=True)
        clauses = []
        values = []
        for token in query.split():
            clauses.append("text LIKE ? ESCAPE '\\'")
            values.append(
                "%"
                + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%"
            )
        if kind:
            clauses.append("kind=?")
            values.append(kind)
        if date:
            clauses.append("date LIKE ?")
            values.append(date + "%")
        sql = (
            "SELECT body FROM records"
            + (" WHERE " + " AND ".join(clauses) if clauses else "")
            + " ORDER BY date,id LIMIT ? OFFSET ?"
        )
        rows = [
            json.loads(r[0]) for r in self.db.execute(sql, values + [limit + 1, offset])
        ]
        report("Keyword search complete")
        return {
            "syncedAt": self.metadata().get("syncedAt"),
            "freshness": "last_synced_snapshot",
            "records": rows[:limit],
            "limit": limit,
            "nextOffset": offset + limit if len(rows) > limit else None,
        }

    def assets(self, limit=20, offset=0):
        if not 1 <= limit <= 100 or not 0 <= offset <= 1000000:
            raise ValueError("invalid_page")
        rows = [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT body FROM assets ORDER BY id LIMIT ? OFFSET ?",
                (limit + 1, offset),
            )
        ]
        return {
            "assets": rows[:limit],
            "nextOffset": offset + limit if len(rows) > limit else None,
            "syncedAt": self.metadata().get("syncedAt"),
        }

    def read(self, identity):
        row = self.db.execute(
            "SELECT body FROM records WHERE id=?", (identity,)
        ).fetchone()
        if not row:
            raise ValueError("record_not_found")
        return {
            "record": json.loads(row[0]),
            "syncedAt": self.metadata().get("syncedAt"),
        }

    def prepare_audio(self, asset, *, snapshot=None):
        with self.operation_lock:
            return self._prepare_audio(asset, snapshot=snapshot)

    def _prepare_audio(self, asset, *, snapshot=None):
        metadata = self.metadata()
        if metadata.get("access") != "text-and-audio-read-only":
            raise ValueError("audio_access_denied")
        if metadata.get("capabilities", {}).get("onDemandAudio") is not True:
            raise ValueError("on_demand_audio_not_supported")
        if snapshot is not None and metadata.get("snapshot") != snapshot:
            raise ValueError("snapshot_changed")
        snapshot = metadata["snapshot"]
        row = self.db.execute("SELECT body FROM assets WHERE id=?", (asset["id"],)).fetchone()
        if not row or json.loads(row[0]).get("contentRevision") != asset.get("contentRevision"):
            raise ValueError("audio_changed: sync again before retrying")
        with self.snapshot_access(snapshot, metadata.get("capabilities", {}), prepare_if_needed=True):
            return self._request_prepared_audio(asset, snapshot)

    def _request_prepared_audio(self, asset, snapshot):
        request = {"op": "prepareAudio", "id": asset["id"], "snapshot": snapshot}
        report("Preparing requested audio on phone", force=True)
        try:
            reply = self.request(request, timeout=90)
        except ValueError as error:
            if str(error) != "snapshot_not_ready" or self.snapshot_lease is not None:
                raise
            # Access may have been reopened since the cache was synchronized.
            # Prepare once, then require the same source version before reading.
            status = self.prepared_status()
            if status.get("lease") is not None:
                # Capabilities changed after the outer audio operation started.
                # Do not use a new lease only for preparation and leave the
                # subsequent download unprotected. An explicit sync can retry.
                self.release_snapshot_lease(status["lease"])
                raise ValueError("snapshot_changed") from None
            if status.get("access") != "text-and-audio-read-only":
                raise ValueError("audio_access_denied") from None
            if status.get("snapshot") != snapshot:
                raise ValueError("snapshot_changed") from None
            reply = self.request(request, timeout=90)
        result = self.accept_prepared_audio(asset, snapshot, reply)
        report("Requested audio ready")
        return result

    def accept_prepared_audio(self, asset, snapshot, reply):
        ready = reply.get("asset")
        if (
            reply.get("snapshot") != snapshot
            or not isinstance(ready, dict)
            or ready.get("id") != asset["id"]
            or type(ready.get("size")) is not int
            or ready["size"] <= 0
            or not isinstance(ready.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", ready["sha256"])
            or ready.get("mime") not in ("audio/mp4", "audio/wav", "audio/x-wav", "audio/x-caf", "audio/aac")
            or not isinstance(ready.get("timeline"), list)
            or not ready["timeline"]
        ):
            raise ValueError("invalid_prepared_audio")
        for span in ready["timeline"]:
            if not isinstance(span, dict):
                raise ValueError("invalid_prepared_audio_timeline")
            start, end = span.get("fileStart"), span.get("fileEnd")
            if (
                type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end
            ):
                raise ValueError("invalid_prepared_audio_timeline")
            try:
                recorded = datetime.fromisoformat(span["recordedStart"].replace("Z", "+00:00"))
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ValueError("invalid_prepared_audio_timeline") from None
            if recorded.tzinfo is None:
                raise ValueError("invalid_prepared_audio_timeline")
        # A prepared descriptor cannot alter the catalogue revision or identity.
        asset = {**asset, **{key: ready[key] for key in ("size", "mime", "sha256", "duration", "timeline")
                             if key in ready}}
        with self.db:
            self.db.execute("UPDATE assets SET body=? WHERE id=?", (json.dumps(asset), asset["id"]))
        return asset

    @staticmethod
    def supports_stream(metadata):
        caps = metadata.get("capabilities", {})
        return (metadata.get("access") == "text-and-audio-read-only"
                and all(caps.get(k) is True for k in ("audioStreamV1", "snapshotLeases", "onDemandAudio")))

    def audio(self, identity):
        with self.operation_lock:
            if not self.supports_stream(self.metadata()) or self.transport:
                return self._audio(identity)
            result = self.audio_batch([identity], _single=True)
            if result["stopped"]:
                raise ValueError(result["stopped"])
            if result["failed"]:
                raise ValueError(result["failed"][0]["error"])
            return result["assets"][0]

    def audio_batch(self, identities=None, *, _single=False, verified=None):
        """Fetch several assets in one operation; None means the whole catalogue.

        One lock, link session and snapshot lease serve every asset. Verified
        cached files need no phone, so repeating an interrupted batch resumes it.
        A failure of one asset is recorded and the batch continues; a connection
        or snapshot failure ends it with the remaining count.
        """
        with self.operation_lock, ExitStack() as lease:
            started = time.perf_counter()
            # An empty text-only catalogue is a refused scope, not a finished batch.
            metadata = self.metadata()
            self.audio_scope(metadata)
            streaming = self.supports_stream(metadata) and self.transport is None
            listed = identities is not None
            if listed:
                identities = list(dict.fromkeys(identities))
            else:
                identities = [row[0] for row in self.db.execute("SELECT id FROM assets ORDER BY id")]
            saved, failed, feedback = {}, [], {}
            stopped = stopped_reason = None
            try:
                if streaming and identities:
                    try:
                        audio_stream.download(self, metadata, identities, lease, feedback, saved, failed,
                                              command=bridge_command, hash_file=sha, publish_json=atomic_json,
                                              grouped=not listed, verified=verified)
                    except audio_stream.StreamUnavailable:
                        # The saved catalogue may predate a phone downgrade. Fall
                        # back only on an explicit rejection before any stream body.
                        streaming = False
                        saved.clear()
                        failed.clear()
                if not streaming:
                    for identity in identities:
                        report("Fetching audio assets", len(saved), len(identities), "assets")
                        try:
                            with muted():
                                saved[identity] = self._audio(identity, lease)
                        except ValueError as error:
                            if str(error).split(":", 1)[0] not in ASSET_FAILURES:
                                raise
                            failed.append({"id": identity, "error": str(error)})
            except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
                stopped = str(error) if isinstance(error, ValueError) else type(error).__name__
                stopped_reason = getattr(error, "preparation_error", None)
            cached = sum(item["cacheHit"] for item in saved.values())
            downloaded = len(saved) - cached
            transferred = sum(item.get("transferredBytes", 0) for item in saved.values())
            if stopped or failed:
                feedback["outcome"] = "audioPartial" if saved else "audioFailed"
            else:
                feedback["outcome"] = "audioSaved"
            lease.close()
            elapsed = time.perf_counter() - started
            # Tiny transfers and cache-heavy checks measure setup or local disk speed.
            if not stopped and not failed and transferred >= 8 * 1024 * 1024 and downloaded >= cached:
                record_audio_rate(self, streaming=streaming, source_device_id=metadata.get("sourceDeviceID"),
                                  downloaded_bytes=transferred, seconds=elapsed)
            finished = downloaded + cached + len(failed)
            # Failed attempts reduce remaining work, but are not verified
            # copies. A lost stream trailer can follow the last file.
            complete = stopped is None and not failed
            if complete or len(saved) < len(identities):
                report("Verified audio", len(saved), len(identities), "assets", force=True)
            if not complete:
                report("Audio transfer incomplete", force=True)
            summary = {
                "requested": len(identities), "downloaded": downloaded, "cached": cached,
                "failed": failed, "stopped": stopped, "remaining": len(identities) - finished,
                "complete": complete,
                "bytesDownloaded": transferred,
                "seconds": round(elapsed, 3),
                "transport": "cache" if cached == len(identities) else "stream-v1" if streaming else "chunks",
                "directory": str(self.root / "audio"),
            }
            if feedback.get("streamRetries"):
                summary["streamRetries"] = feedback["streamRetries"]
            if stopped in CONNECTION_HINTS:
                summary["hint"] = CONNECTION_HINTS[stopped]
            if stopped_reason:
                summary["preparationError"] = stopped_reason
            if listed:
                # A whole catalogue can be hundreds of paths; each saved file's
                # adjacent .asset.json already identifies it.
                summary["assets"] = [
                    saved[key] if _single else {"id": key, "path": saved[key]["path"], "cacheHit": saved[key]["cacheHit"]}
                    for key in identities if key in saved
                ]
            return summary

    @staticmethod
    def audio_scope(metadata):
        if metadata.get("access") == "text-only-read-only":
            raise ValueError(
                "audio_access_denied: enable text and audio on the phone, then sync"
            )

    def _audio(self, identity, lease=None):
        metadata = self.metadata()
        self.audio_scope(metadata)
        row = self.db.execute(
            "SELECT body FROM assets WHERE id=?", (identity,)
        ).fetchone()
        if not row:
            raise ValueError("asset_not_in_synced_snapshot")
        asset = json.loads(row[0])
        snapshot = metadata["snapshot"]
        suffixes = {
            "audio/mp4": ".m4a", "audio/wav": ".wav", "audio/x-wav": ".wav",
            "audio/x-caf": ".caf", "audio/aac": ".aac",
        }
        # Identical bytes may belong to distinct recordings/timelines. Keep
        # each on-demand asset's adjacent provenance file independent.
        asset_suffix = (
            "-" + hashlib.sha256(identity.encode()).hexdigest()
            if asset.get("preparation") == "on-demand" else ""
        )
        saved_hash = str(asset.get("sha256", ""))
        if re.fullmatch("[0-9a-f]{64}", saved_hash):
            cached = self.root / "audio" / (saved_hash + asset_suffix + suffixes.get(asset.get("mime"), ".bin"))
            if cached.is_file() and sha(cached) == saved_hash:
                report("Using verified cached audio", force=True)
                return {"path": str(cached), "asset": asset, "cacheHit": True}
        with ExitStack() as own:
            # A batch keeps the lease of its first download until its last.
            (own if lease is None else lease).enter_context(
                self.snapshot_access(snapshot, metadata.get("capabilities", {}), prepare_if_needed=True)
            )
            return self._download_audio(identity, asset, snapshot, asset_suffix, suffixes)

    def _download_audio(self, identity, asset, snapshot, asset_suffix, suffixes):
        started = time.perf_counter()
        if asset.get("preparation") == "on-demand":
            asset = self.prepare_audio(asset, snapshot=snapshot)
        prepared = time.perf_counter()
        expected = asset["sha256"]
        size = asset["size"]
        if (
            not re.fullmatch("[0-9a-f]{64}", expected)
            or type(size) is not int
            or size < 0
        ):
            raise ValueError("invalid_asset_metadata")
        folder = self.root / "audio"
        folder.mkdir(mode=0o700, exist_ok=True)
        suffix = suffixes.get(asset.get("mime"), ".bin")
        target = folder / (expected + asset_suffix + suffix)
        temporary = folder / (expected + asset_suffix + ".partial")
        if target.exists() and sha(target) == expected:
            report("Using verified cached audio", force=True)
            return {"path": str(target), "asset": asset, "cacheHit": True}
        offset = temporary.stat().st_size if temporary.exists() else 0
        if offset > size:
            raise ValueError("partial_size_invalid")
        preparation_retried = False
        resumed, requests = offset, 0
        capabilities = self.metadata().get("capabilities")
        large = (
            not self.small_audio_chunks and isinstance(capabilities, dict)
            and capabilities.get("largeAudioChunks") is True
        )
        chunk = LARGE_AUDIO_CHUNK_BYTES if large else AUDIO_CHUNK_BYTES
        report("Downloading audio", offset, size, "bytes", force=True)
        with temporary.open("ab") as out:
            os.chmod(temporary, 0o600)
            while offset < size:
                length = min(chunk, size - offset)
                request = {
                    "op": "audio", "id": identity, "offset": offset,
                    "length": length, "snapshot": snapshot,
                }
                requests += 1
                try:
                    reply = self.request(request)
                except ValueError as error:
                    code = str(error)
                    if length > AUDIO_CHUNK_BYTES and code in (
                        "invalid_range", "awaiting_phone_or_wrong_password",
                        "authentication_or_connection_failed", "phone_connection_timed_out",
                    ):
                        # The phone no longer accepts the size it advertised at
                        # the last sync, or the link could not carry the larger
                        # frame in time. The original size worked on both.
                        chunk = AUDIO_CHUNK_BYTES
                        if code == "invalid_range":
                            self.small_audio_chunks = True
                        continue
                    if code != "audio_not_prepared" or preparation_retried or asset.get("preparation") != "on-demand":
                        raise
                    preparation_retried = True
                    refreshed = self.prepare_audio(asset, snapshot=snapshot)
                    if refreshed["sha256"] != expected or refreshed["size"] != size:
                        raise ValueError("audio_changed: sync again before retrying") from None
                    continue
                data = base64.b64decode(reply["data"], validate=True)
                if (
                    reply.get("snapshot") != snapshot
                    or reply["offset"] != offset
                    or reply["sha256"] != expected
                    or reply["size"] != size
                    or len(data) != length
                    or hashlib.sha256(data).hexdigest() != reply["chunkSHA256"]
                ):
                    raise ValueError("audio_chunk_integrity_failed")
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
                offset += len(data)
                report("Downloading audio", offset, size, "bytes")
        transferred = time.perf_counter()
        report("Verifying downloaded audio")
        if sha(temporary) != expected:
            # Retain evidence without retrying a corrupt partial forever.
            temporary.replace(
                temporary.with_name(
                    expected + ".corrupt-" + datetime.now().strftime("%Y%m%d%H%M%S%f")
                )
            )
            raise ValueError(
                "audio_hash_mismatch: corrupt partial retained; retry starts clean"
            )
        temporary.replace(target)
        atomic_json(target.with_suffix(".asset.json"), asset)
        report("Audio saved and verified")
        return {
            "path": str(target), "asset": asset, "cacheHit": False,
            "timings": {
                "prepareSeconds": round(prepared - started, 3),
                "transferSeconds": round(transferred - prepared, 3),
                "verifySeconds": round(time.perf_counter() - transferred, 3),
            },
            "transferRequests": requests,
            "transferredBytes": size - resumed,
        }


def bridge():
    """Return the macOS link program, building it when its sources changed.

    Asking SwiftPM where the program is takes about half a second, and this used
    to run before every phone request: forty times for a 10 MB recording. A
    record of the sources the present build came from answers without SwiftPM.
    """
    global _link_binary
    if _link_binary is not None:
        return _link_binary
    if sys.platform != "darwin":
        raise ValueError("macOS_required_for_live_connection")
    package = HERE / "link"
    build = package / ".build"
    build.mkdir(exist_ok=True)
    # Multiple agent processes can request data simultaneously; serialize compilation.
    with (build / "auday-build.lock").open("a+b") as lock:
        lock_file(lock)
        digest = hashlib.sha256()
        for path in sorted([package / "Package.swift", *package.glob("Sources/**/*.swift")]):
            digest.update(path.relative_to(package).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        built = {"sources": digest.hexdigest()}
        record = build / "auday-link.json"
        try:
            saved = json.loads(record.read_text(encoding="utf-8"))
            binary = build / saved["binary"]
            if saved["sources"] == built["sources"] and binary.is_file():
                _link_binary = binary
                return binary
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if not shutil.which("swift"):
            raise ValueError("swift_missing: install Xcode Command Line Tools")
        output = subprocess.run(
            ["swift", "build", "--package-path", str(package), "--show-bin-path"],
            text=True,
            capture_output=True,
            check=True,
        )
        binary = Path(output.stdout.strip()) / "auday-link"
        subprocess.run(
            ["swift", "build", "--package-path", str(package)],
            stdout=sys.stderr,
            check=True,
        )
        try:
            built["binary"] = binary.relative_to(build).as_posix()
            atomic_json(record, built)
        except (ValueError, OSError):
            pass  # Without the record SwiftPM is asked again by the next command.
        _link_binary = binary
        return binary


def bridge_command():
    if is_windows():
        return [sys.executable, str(HERE / "windows_link.py")]
    return [str(bridge())]


def bridge_result(command):
    # Inherit the controlling terminal for hidden pairing. Consume only JSON
    # stdout so that failures never print a second error containing arguments.
    result = subprocess.run(command, stdout=subprocess.PIPE)
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise ValueError("connection_failed") from None
    if not isinstance(payload, dict):
        raise ValueError("connection_failed")
    if result.returncode or payload.get("ok") is False:
        raise ValueError(payload.get("error", "connection_failed"))
    return payload


def main():
    if is_windows():
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=None,
                        help="Data root for this command; otherwise AUDAY_HOME, the saved data-root setting, or the platform default")
    parser.add_argument("--profile", default="default")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor")
    location = commands.add_parser("data-root", help="Show, save or clear the data root used when --home is omitted")
    location_action = location.add_mutually_exclusive_group()
    location_action.add_argument("--save", action="store_true",
                                 help="Use this command's data root for later commands without --home")
    location_action.add_argument("--clear", action="store_true",
                                 help="Return later commands to AUDAY_HOME or the platform default")
    discover = commands.add_parser("discover")
    discover.add_argument("--peer-to-peer", action="store_true")
    for name in ["pair", "pair-window", "reconnect"]:
        pair = commands.add_parser(name)
        target = pair.add_mutually_exclusive_group(required=True)
        target.add_argument("--service")
        target.add_argument("--host")
        pair.add_argument("--port", type=int)
        pair.add_argument("--peer-to-peer", action="store_true")
        if name != "reconnect":
            pair.add_argument("--new-library", action="store_true",
                              help="Start a separate library here even though this profile exists under another data root")
    sync = commands.add_parser("sync")
    sync.add_argument("--audio", choices=["all", "on-demand"],
                      help="Confirm all missing recordings or defer audio. Otherwise ask before syncing.")
    sync.add_argument("--expected-snapshot", help="Limit this choice to a previously previewed snapshot")
    sync.add_argument("--mode", choices=["incremental", "full"], default="incremental",
                      help="Reuse verified unchanged records by default; full downloads all text again")
    library = commands.add_parser("library", help="Maintain readable files from the saved library, without the phone")
    library.add_argument("--language", choices=["en", "zh-CN"], default=None,
                         help="Choose file labels; otherwise preserve the library's saved language")
    status = commands.add_parser("status")
    status.add_argument("--live", action="store_true")
    search = commands.add_parser("search")
    search.add_argument("query", nargs="?", default="")
    search.add_argument(
        "--kind", choices=["transcript", "highlight", "summary", "reflection", "memory"]
    )
    search.add_argument("--date")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)
    search.add_argument("--mode", choices=["keyword", "semantic"], default="keyword")
    assets = commands.add_parser("assets")
    assets.add_argument("--limit", type=int, default=20)
    assets.add_argument("--offset", type=int, default=0)
    read = commands.add_parser("read")
    read.add_argument("id")
    audio = commands.add_parser("audio", help="Fetch verified audio; several IDs or --all share one connection session")
    audio.add_argument("id", nargs="*")
    audio.add_argument("--all", action="store_true", help="Fetch every asset of the synchronized catalogue")
    export = commands.add_parser("export", help="Export cached text as readable daily Markdown files")
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--language", choices=["en", "zh-CN"], default="en")
    semantic_setup = commands.add_parser("configure-semantic", help="Configure an existing local embedding model")
    semantic_setup.add_argument("--model", type=Path, required=True)
    semantic_setup.add_argument("--server", type=Path, required=True)
    commands.add_parser("index", help="Build or update the local semantic index")
    commands.add_parser("index-status", help="Check semantic index coverage and freshness")
    setup = commands.add_parser("setup", help="Inspect or prepare first-use capabilities")
    capability = setup.add_mutually_exclusive_group()
    capability.add_argument("--semantic", action="store_true")
    capability.add_argument("--defer-semantic", action="store_true")
    capability.add_argument("--audio", action="store_true")
    setup.add_argument("--model", choices=["small", "turbo"])
    setup.add_argument("--diarize", action=argparse.BooleanOptionalAction, default=True)
    transcribe = commands.add_parser("transcribe", help="Transcribe with the prepared private audio runtime")
    transcribe.add_argument("--audio", type=Path, required=True)
    transcribe.add_argument("--output", type=Path, required=True)
    transcribe.add_argument("--language", default="auto")
    transcribe.add_argument("--diarize", action=argparse.BooleanOptionalAction, default=True)
    transcribe.add_argument("--threads", type=int, default=4)
    transcribe.add_argument("--speakers", type=int)
    transcribe.add_argument("--asset-metadata", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "data-root" and args.clear:
        # Before resolving, so an unavailable saved root can still be cleared.
        data_root.clear_home()
    args.home, home_source = data_root.resolve_home(args.home)
    if args.command == "data-root":
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.profile):
            raise ValueError("invalid_profile_name")
        if args.save:
            data_root.save_home(args.home)
        dump(data_root.describe(args.home, home_source, args.profile))
        return
    if args.command == "doctor":
        from first_run import setup_status
        dump(
            {
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "tools": {
                    x: shutil.which(x) for x in ["swift", "ffmpeg", "whisper-cli", "uv"]
                },
                "version": (HERE.parent / "VERSION").read_text().strip(),
                "companionProtocol": "auday-workflow-link-v2",
                "phoneSupport": "compatible-build-required",
                "liveConnectionSupported": sys.platform in ("darwin", "win32"),
                "dataRoot": str(args.home.expanduser().resolve()),
                "dataRootSource": home_source,
                "runtimeRoot": str(data_root.support_root(args.home)),
                "capabilities": setup_status(args.home, args.profile),
            }
        )
        return
    if args.command == "setup":
        import first_run
        if args.semantic:
            result = first_run.setup_semantic(args.home, args.profile)
        elif args.defer_semantic:
            result = first_run.defer_semantic(args.home, args.profile)
        elif args.audio:
            from audio_setup import setup_audio
            result = setup_audio(
                args.home, model=args.model or first_run.recommended_audio_model(), diarize=args.diarize,
            )
        else:
            result = first_run.setup_status(args.home, args.profile)
            result["recommendedAudioModel"] = first_run.recommended_audio_model()
        dump(result)
        return
    if args.command == "transcribe":
        from audio_setup import transcribe as transcribe_local
        dump(transcribe_local(
            args.home, args.audio, args.output, language=args.language, diarize=args.diarize,
            threads=args.threads, speakers=args.speakers, asset_metadata=args.asset_metadata,
        ))
        return
    if args.command == "discover":
        result = bridge_result(bridge_command() + ["discover"]
                               + (["--peer-to-peer"] if args.peer_to_peer else []))
        if result.get("services") == []:
            result["hint"] = CONNECTION_HINTS["phone_service_not_found_keep_connection_page_open"]
        dump(result)
        return
    if args.command == "export":
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.profile):
            raise ValueError("invalid_profile_name")
        from library_export import export_library
        database = args.home.expanduser().resolve() / args.profile / "library.sqlite"
        dump(export_library(database, args.output, args.language, progress=report))
        return
    if args.command in ("configure-semantic", "index", "index-status") or (
        args.command == "search" and args.mode == "semantic"
    ):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.profile):
            raise ValueError("invalid_profile_name")
        import semantic_search
        root = args.home.expanduser().resolve() / args.profile
        if args.command == "configure-semantic":
            result = semantic_search.configure(root, args.model, args.server)
        elif args.command == "index":
            result = semantic_search.build_index(root)
        elif args.command == "index-status":
            result = semantic_search.status(root)
        else:
            if args.offset:
                raise ValueError("semantic_offset_not_supported: narrow the query, date or kind")
            result = semantic_search.search(root, args.query, args.kind, args.date, args.limit)
        dump(result)
        return
    if args.command in ("pair", "pair-window", "sync", "reconnect"):
        # Ask before Auday() creates a profile folder and an empty library here.
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.profile):
            raise ValueError("invalid_profile_name")
        if args.command in ("sync", "reconnect"):
            data_root.ensure_paired_here(args.home, args.profile)
        else:
            data_root.ensure_single_library(args.home, args.profile, args.new_library)
    app = Auday(args.home, args.profile)
    try:
        if args.command in ["pair", "pair-window", "reconnect"]:
            if args.command == "pair-window":
                bridge_command()
                command = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--home",
                    str(args.home),
                    "--profile",
                    args.profile,
                    "pair",
                ]
                if args.service:
                    command += ["--service", args.service]
                else:
                    if args.port is None or not 0 < args.port < 65536:
                        raise ValueError("valid_port_required")
                    command += ["--host", args.host, "--port", str(args.port)]
                if args.peer_to_peer:
                    command += ["--peer-to-peer"]
                if args.new_library:
                    command += ["--new-library"]
                if is_windows():
                    # The new console owns hidden input; the assistant receives
                    # only this pending status, never the communication secret.
                    environment = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
                    subprocess.Popen(command, creationflags=subprocess.CREATE_NEW_CONSOLE,
                                     close_fds=True, env=environment)
                    dump({"status": "awaiting_local_password_input"})
                    return
                launcher = app.root / "pair.command"
                launcher.write_text("#!/bin/zsh\n" + shlex.join(command) + "\n", encoding="utf-8")
                os.chmod(launcher, 0o700)
                subprocess.run(["open", str(launcher)], check=True)
                dump(
                    {
                        "status": "awaiting_local_password_input",
                        "launcher": str(launcher),
                    }
                )
                return
            command = ["pair", "--profile", app.keychain_account]
            config = {}
            if args.service:
                command += ["--service", args.service]
                config["service"] = args.service
            else:
                if args.port is None or not 0 < args.port < 65536:
                    raise ValueError("valid_port_required")
                command += ["--host", args.host, "--port", str(args.port)]
                config.update(host=args.host, port=args.port)
            if args.peer_to_peer:
                command += ["--peer-to-peer"]
            config["peerToPeer"] = args.peer_to_peer
            if args.command == "reconnect":
                dump(app.reconnect(config))
            else:
                with app.operation_lock:
                    paired = bridge_result(bridge_command() + command)
                    if paired.get("ok") is not True:
                        raise ValueError("pair_failed")
                    atomic_json(app.root / "connection.json", config)
                    dump(paired)
        elif args.command == "sync":
            from sync_choices import sync_workflow
            result = sync_workflow(app, mode=args.mode, audio=args.audio, expected_snapshot=args.expected_snapshot,
                                   interactive=sys.stdin.isatty() and sys.stderr.isatty())
            dump(result)
            if result.get("complete") is False:
                sys.exit(1)
        elif args.command == "library":
            dump(app.library(language=args.language))
        elif args.command == "status":
            cache = app.metadata()
            result = {
                "cache": cache,
                "phone": app.request({"op": "status"}) if args.live else "not_probed",
                "dataRoot": str(app.root.parent),
                "dataRootSource": home_source,
            }
            if not cache:
                others = data_root.other_libraries(args.home, args.profile)
                if others:
                    result["otherLibraries"] = others
            dump(result)
        elif args.command == "search":
            dump(app.search(args.query, args.kind, args.date, args.limit, args.offset))
        elif args.command == "assets":
            dump(app.assets(args.limit, args.offset))
        elif args.command == "read":
            dump(app.read(args.id))
        elif args.command == "audio":
            if bool(args.id) == args.all:
                raise ValueError("audio_requires_asset_ids_or_all")
            if len(args.id) == 1:
                dump(app.audio(args.id[0]))
            else:
                result = app.audio_batch(None if args.all else args.id)
                dump(result)
                if not result["complete"]:
                    sys.exit(1)
    finally:
        app.close()


if __name__ == "__main__":
    try:
        main()
    except data_root.DecisionRequired as decision:
        dump(decision.payload())
        sys.exit(1)
    except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        dump(error_payload(error))
        sys.exit(1)
