"""Receive ordered, bounded audio batches from an authenticated Auday link."""

from contextlib import contextmanager
import hashlib
import json
import os
import re
import struct
import subprocess
import time
import uuid

from audio_plan import audio_paths, fingerprint, resumable_offset
from progress import report

MAX_BATCH = 64
BUFFER_BYTES = 512 * 1024
MAX_HEADER = 2 * 1024 * 1024


class StreamUnavailable(ValueError):
    """A previously synced phone has reverted to the original protocol."""


@contextmanager
def open_stream(command, config, request):
    # No secret or endpoint in argv. Only the native helper opens a TLS socket.
    payload = json.dumps(dict(config, request=request, timeout=90), allow_nan=False).encode() + b"\n"
    if len(payload) > MAX_HEADER:
        raise ValueError("request_too_large")
    process = subprocess.Popen(command + ["stream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, bufsize=BUFFER_BYTES)
    try:
        with process.stdin:
            process.stdin.write(payload)
        yield process.stdout
    finally:
        # The terminal frame delimits the batch. Waiting for a TLS half-close
        # would stall until the phone's drain deadline on some OS versions.
        process.stdout.close()
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                if process.poll() is None:
                    raise
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def header(reader):
    prefix = reader.read(4)
    if len(prefix) != 4:
        raise ValueError("audio_stream_interrupted")
    length = struct.unpack(">I", prefix)[0]
    if not 0 < length <= MAX_HEADER:
        raise ValueError("invalid_audio_frame")
    data = reader.read(length)
    if len(data) != length:
        raise ValueError("audio_stream_interrupted")
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("invalid_audio_frame") from None
    if not isinstance(value, dict) or type(value.get("ok")) is not bool:
        raise ValueError("invalid_audio_frame")
    return value


def check_source(reply, snapshot, device):
    if reply.get("sourceDeviceID") != device:
        raise ValueError("source_device_changed")
    if reply.get("snapshot") != snapshot:
        raise ValueError("snapshot_changed")


def request_item(root, asset):
    result = {"id": asset["id"], "offset": 0}
    offset = resumable_offset(root, asset)
    if offset:
        result.update(offset=offset, sha256=asset["sha256"])
    return result


def receive_file(reader, app, request, reply, original, snapshot, started, publish_json):
    offset = reply.get("offset")
    ready = reply.get("asset")
    if (type(offset) is not int or offset not in (0, request["offset"])
            or not isinstance(ready, dict) or type(ready.get("size")) is not int
            or not 0 < ready["size"] <= 2**63 - 1 or offset > ready["size"]
            or (offset and request.get("sha256") != ready.get("sha256"))):
        raise ValueError("invalid_audio_offset")
    # Persist verified descriptor fields before the first byte. A dropped
    # connection can resume this exact revision on the next explicit request.
    asset = app.accept_prepared_audio(original, snapshot, reply)
    target, partial = audio_paths(app.root, asset)
    if target is None or partial.is_symlink() or target.is_symlink():
        raise ValueError("invalid_audio_destination")
    target.parent.mkdir(mode=0o700, exist_ok=True)
    if target.parent.is_symlink():
        raise ValueError("invalid_audio_destination")
    if offset and (not partial.is_file() or partial.stat().st_size != offset):
        raise ValueError("partial_size_invalid")
    prepared = time.perf_counter()
    remaining = asset["size"] - offset
    with partial.open("ab" if offset else "wb") as out:
        os.chmod(partial, 0o600)
        while remaining:
            data = reader.read(min(remaining, BUFFER_BYTES))
            if not data:
                raise ValueError("audio_stream_interrupted")
            out.write(data)
            remaining -= len(data)
        out.flush()
        os.fsync(out.fileno())
    transferred = time.perf_counter()
    # Verify the actual file including the pre-existing prefix, then publish.
    with partial.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != asset["sha256"]:
        partial.replace(partial.with_name(digest + ".corrupt-" + uuid.uuid4().hex))
        raise ValueError("audio_hash_mismatch")
    # An interrupted sidecar write leaves a verified, resumable .partial
    # instead of publishing a file with no provenance.
    publish_json(target.with_suffix(".asset.json"), asset)
    partial.replace(target)
    return {
        "path": str(target), "asset": asset, "cacheHit": False,
        "timings": {"prepareSeconds": round(prepared - started, 3),
                    "transferSeconds": round(transferred - prepared, 3),
                    "verifySeconds": round(time.perf_counter() - transferred, 3)},
        "transferRequests": 1, "transferredBytes": asset["size"] - offset,
    }


def download(app, metadata, identities, stack, feedback, saved, failed, *, command, hash_file,
             publish_json, grouped, verified):
    """Fill saved and failed in place. Only fully verified files count as downloaded."""
    device, snapshot = metadata["sourceDeviceID"], metadata["snapshot"]
    pending = []
    for index, identity in enumerate(identities):
        if index % 100 == 0:
            report("Verifying existing audio", index, len(identities), "assets")
        row = app.db.execute("SELECT body FROM assets WHERE id=?", (identity,)).fetchone()
        if row is None:
            failed.append({"id": identity, "error": "asset_not_in_synced_snapshot"})
            continue
        asset = json.loads(row[0])
        if not isinstance(asset, dict) or asset.get("id") != identity:
            raise ValueError("invalid_asset_metadata")
        target, _ = audio_paths(app.root, asset)
        if (target is not None and not target.parent.is_symlink() and not target.is_symlink() and target.is_file()
                and ((verified is not None and verified.get(target) == fingerprint(target))
                     or hash_file(target) == asset["sha256"])):
            sidecar = target.with_suffix(".asset.json")
            if not sidecar.exists():
                publish_json(sidecar, asset)
            saved[identity] = {"path": str(target), "asset": asset, "cacheHit": True}
        else:
            pending.append(asset)
    if not pending:
        return
    if grouped:
        # Related regions in older recordings share a materialized archive.
        # Keep them together for full sync. Explicit selections retain their order.
        pending.sort(key=lambda row: tuple(str(row.get(key, "")) for key in
                                          ("sessionID", "fragmentID", "start", "id")))
    stack.enter_context(app.snapshot_access(snapshot, metadata["capabilities"], prepare_if_needed=True,
                                            audio_feedback=feedback))
    if not app.snapshot_lease:
        raise ValueError("invalid_snapshot_lease")
    config = app.config()
    config["profile"] = app.keychain_account
    report("Receiving audio files", len(saved) + len(failed), len(identities), "assets", force=True)
    position = 0
    resumed_bytes = 0
    while position < len(pending):
        # Advance only through fully handled items. If a file is interrupted,
        # the next request starts with that same recording, in the same lease.
        batch = pending[position:position + MAX_BATCH]
        items = [request_item(app.root, asset) for asset in batch]
        request = {"op": "audioStream", "snapshot": snapshot,
                   "lease": app.snapshot_lease["lease"], "items": items}
        if app.snapshot_lease["reportsProgress"]:
            request["syncProgress"] = {"completed": position, "total": len(pending)}
        started = time.perf_counter()
        first = position
        try:
            with open_stream(command(), config, request) as reader:
                for item, asset in zip(items, batch):
                    reply = header(reader)
                    if not reply["ok"]:
                        code = reply.get("error")
                        if not isinstance(code, str) or not re.fullmatch("[a-z_]{1,80}", code):
                            raise ValueError("invalid_audio_frame")
                        if "id" not in reply:
                            if not position and not feedback.get("streamRetries") and code in (
                                "read_only_operation_not_supported", "read_only", "invalid_request", "unsupported_operation",
                            ):
                                raise StreamUnavailable(code)
                            raise ValueError(code)
                        if reply["id"] != item["id"]:
                            raise ValueError("invalid_audio_frame")
                        failed.append({"id": item["id"], "error": code})
                    else:
                        check_source(reply, snapshot, device)
                        try:
                            result = receive_file(reader, app, item, reply, asset, snapshot, started, publish_json)
                            if resumed_bytes and reply["offset"]:
                                result["transferredBytes"] += resumed_bytes
                            saved[item["id"]] = result
                        except ValueError as error:
                            if str(error) != "audio_hash_mismatch":
                                raise
                            failed.append({"id": item["id"], "error": "audio_hash_mismatch"})
                    position += 1
                    resumed_bytes = 0
                    done = len(saved) + len(failed)
                    if done < len(identities):
                        report("Receiving audio files", done, len(identities), "assets")
                    started = time.perf_counter()
                end = header(reader)
                check_source(end, snapshot, device)
                if (not end["ok"] or end.get("complete") is not True or type(end.get("count")) is not int
                        or end["count"] != len(items)):
                    raise ValueError("invalid_audio_stream_end")
        except ValueError as error:
            # Never turn a missing trailer, refused scope, invalid frame or bad
            # digest into successful completion. A transient drop can recover
            # only if the same phone still acknowledges the original lease.
            if (str(error) not in ("audio_stream_interrupted", "connection_closed", "phone_unreachable")
                    or position >= first + len(items) or feedback.get("streamRetries")
                    or not app.confirm_resume(snapshot, audio=True)):
                raise
            old = pending[position]
            row = app.db.execute("SELECT body FROM assets WHERE id=?", (old["id"],)).fetchone()
            current = json.loads(row[0]) if row else None
            if (not isinstance(current, dict) or current.get("id") != old["id"]
                    or current.get("contentRevision") != old.get("contentRevision")):
                raise ValueError("invalid_asset_metadata") from None
            # A successful header persisted the exact SHA before any file data.
            # Count the prefix received on this attempt, excluding older partials.
            resumed_bytes = max(0, resumable_offset(app.root, current) - items[position - first]["offset"])
            pending[position] = current
            feedback["streamRetries"] = 1
            report("Reconnected to the same phone. Resuming interrupted audio", force=True)
    report("Audio stream verified", len(saved), len(identities), "assets", force=True)
