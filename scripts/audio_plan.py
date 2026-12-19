"""Local estimates for a verified phone catalogue. Never prepare or download audio here."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3

from progress import report


_HASH = re.compile("[0-9a-f]{64}")
_SUFFIXES = {"audio/mp4": ".m4a", "audio/wav": ".wav", "audio/x-wav": ".wav",
             "audio/x-caf": ".caf", "audio/aac": ".aac"}
_MAX_BYTES = 2**63 - 1
# Fallback payload rates, including normal per-file overhead. Decimal bytes/s.
_DEFAULT_RATE = {False: 5_000_000, True: 25_000_000}


def audio_paths(root, asset):
    """Return the final and resumable path under a profile, or no paths before preparation."""
    key = asset.get("sha256")
    if not isinstance(key, str) or not _HASH.fullmatch(key):
        return None, None
    if asset.get("preparation") == "on-demand":
        identity = asset.get("id")
        if not isinstance(identity, str) or not identity:
            return None, None
        key += "-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
    base = Path(root) / "audio" / key
    mime = asset.get("mime")
    suffix = _SUFFIXES.get(mime, ".bin") if isinstance(mime, str) else ".bin"
    return base.with_suffix(suffix), base.with_suffix(".partial")


def _rate_key(source_device_id, streaming):
    return hashlib.sha256(source_device_id.encode("utf-8")).hexdigest(), int(streaming is True)


def _rate(app, streaming, source_device_id):
    if isinstance(source_device_id, str) and source_device_id:
        try:
            row = app.db.execute(
                "SELECT bytes_per_second FROM audio_transfer_rates WHERE phone=? AND streaming=?",
                _rate_key(source_device_id, streaming),
            ).fetchone()
            if row and type(row[0]) is int and 0 < row[0] <= _MAX_BYTES:
                return row[0], "measured"
        except sqlite3.Error:
            pass  # The first plan does not create tables or write to the cache.
    override = os.environ.get("AUDAY_AUDIO_BYTES_PER_SECOND", "")
    if re.fullmatch("[0-9]{1,18}", override) and int(override) > 0:
        return int(override), "configured"
    return _DEFAULT_RATE[streaming is True], "default"


def record_audio_rate(app, *, streaming, source_device_id, downloaded_bytes, seconds):
    """Store an optional local speed estimate from a successfully verified batch."""
    if (not isinstance(source_device_id, str) or not source_device_id
            or type(downloaded_bytes) is not int or not 0 < downloaded_bytes <= _MAX_BYTES
            or type(seconds) not in (int, float) or not 0 < seconds <= _MAX_BYTES):
        return
    rate = downloaded_bytes / seconds
    if not 1 <= rate <= _MAX_BYTES:
        return
    try:
        if app.db.in_transaction:
            return  # Never commit an outstanding source transaction for a timing sample.
        with app.db:
            app.db.execute(
                "CREATE TABLE IF NOT EXISTS audio_transfer_rates("
                "phone TEXT, streaming INTEGER, bytes_per_second INTEGER, PRIMARY KEY(phone,streaming))"
            )
            app.db.execute(
                "INSERT INTO audio_transfer_rates VALUES(?,?,?) "
                "ON CONFLICT(phone,streaming) DO UPDATE SET bytes_per_second="
                "CAST((audio_transfer_rates.bytes_per_second + excluded.bytes_per_second) / 2 AS INTEGER)",
                (*_rate_key(source_device_id, streaming), round(rate)),
            )
    except sqlite3.Error:
        pass  # A download remains successful even when the timing could not be saved.


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _recording_key(source, asset):
    # Bind a cache lookup to one phone and one offered recording revision.
    return _digest([source, asset["id"], asset["contentRevision"], asset.get("sessionID"),
                    asset.get("fragmentID"), asset.get("regionID"), asset.get("start")])


def _prepared_digest(asset):
    # The phone can revise its estimate without changing either the snapshot
    # or the recording. The sidecar retains the estimate at download time.
    return _digest({key: value for key, value in asset.items() if key != "estimatedBytes"})


def remember_audio(db, source, assets):
    """Keep only fingerprints when a text-only snapshot retires the catalogue."""
    db.execute("DELETE FROM audio_fingerprints")
    db.executemany(
        "INSERT INTO audio_fingerprints VALUES(?,?,?)",
        ((_recording_key(source, asset), asset["sha256"], _prepared_digest(asset))
         for asset in assets if asset.get("preparation") == "on-demand"
         and _HASH.fullmatch(str(asset.get("contentRevision", "")))
         and _HASH.fullmatch(str(asset.get("sha256", "")))),
    )


def restore_audio_metadata(app, status, assets):
    """Reattach preparation metadata only after this phone offers audio again.

    A sidecar alone cannot introduce a recording or declare a cache hit. The
    preflight and both download paths still verify the actual file bytes.
    """
    if not assets or status["access"] != "text-and-audio-read-only":
        return
    previous = app.metadata()
    source = status["sourceDeviceID"]
    if previous.get("access") != "text-only-read-only" or previous.get("sourceDeviceID") != source:
        return
    fingerprints = {key: (digest, body) for key, digest, body in app.db.execute(
        "SELECT recording,sha256,body_sha256 FROM audio_fingerprints"
    )}
    if not fingerprints:
        return
    for index, asset in enumerate(assets):
        if asset.get("preparation") != "on-demand" or "sha256" in asset:
            continue
        entry = fingerprints.get(_recording_key(source, asset))
        if not entry:
            continue
        digest, body_hash = entry
        target, _ = audio_paths(app.root, {**asset, "sha256": digest})
        if target is None:
            continue
        sidecar = target.with_suffix(".asset.json")
        try:
            if (sidecar.parent.is_symlink() or sidecar.is_symlink() or not sidecar.is_file()
                    or sidecar.stat().st_size > 2 * 1024 * 1024):
                continue
            old = json.loads(sidecar.read_bytes())
            if (not isinstance(old, dict) or old.get("sha256") != digest or _prepared_digest(old) != body_hash
                    or old.get("id") != asset["id"] or old.get("contentRevision") != asset["contentRevision"]):
                continue
            old.pop("estimatedBytes", None)
            restored = {**old, **asset}
            recording, _ = audio_paths(app.root, restored)
            if recording is not None and not recording.is_symlink() and recording.is_file():
                assets[index] = restored
        except (OSError, ValueError, RecursionError):
            continue


def _prepared(app, asset):
    """Use the last prepared hash for the same version of this recording only."""
    revision = asset.get("contentRevision")
    if (asset.get("preparation") != "on-demand" or not isinstance(revision, str)
            or not _HASH.fullmatch(revision) or "sha256" in asset):
        return asset
    row = app.db.execute("SELECT body FROM assets WHERE id=?", (asset["id"],)).fetchone()
    if not row:
        return asset
    try:
        old = json.loads(row[0])
    except (ValueError, TypeError, RecursionError):
        return asset
    if (not isinstance(old, dict) or old.get("id") != asset["id"]
            or old.get("contentRevision") != revision):
        return asset
    return {**old, **asset}


def fingerprint(path):
    """Recheck a file validated earlier in the same locked operation only."""
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def cache_intact(verified):
    """Check the preflight copies again after publishing a potentially large library."""
    try:
        return all(not path.parent.is_symlink() and not path.is_symlink()
                   and fingerprint(path) == original for path, original in verified.items())
    except OSError:
        return False


def _matches(path, size, digest, verified=None):
    try:
        if path.is_symlink() or not path.is_file():
            return False
        initial = fingerprint(path)
        if initial[2] != size:
            return False
        # Content-addressed paths include the expected digest. Reuse hashes only
        # within the same lock and never across a prompt or separate sync.
        if verified is not None and verified.get(path) == initial:
            return True
        with path.open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != digest:
                return False
        if fingerprint(path) != initial:
            return False
        if verified is not None:
            verified[path] = initial
        return True
    except OSError:
        return False


def resumable_offset(root, asset):
    """Only reuse a prefix associated with the expected digest and recording."""
    _, partial = audio_paths(root, asset)
    size = asset.get("size")
    if partial is None or type(size) is not int or not 0 < size <= _MAX_BYTES:
        return 0
    try:
        if not partial.parent.is_symlink() and not partial.is_symlink() and partial.is_file():
            offset = partial.stat().st_size
            if offset < size or (offset == size and _matches(partial, size, asset["sha256"])):
                return offset
    except OSError:
        pass
    return 0


def _size(asset):
    size = asset.get("size")
    if type(size) is int and 0 <= size <= _MAX_BYTES and (size or asset.get("preparation") != "on-demand"):
        return "exact", size, size
    estimate = asset.get("estimatedBytes")
    if type(estimate) is int and 0 < estimate <= _MAX_BYTES:
        return "phoneEstimate", estimate, estimate
    duration = asset.get("duration")
    if type(duration) in (float, int) and 0 < duration <= _MAX_BYTES / 8_000:
        return "duration", math.ceil(4_000 * duration), math.ceil(8_000 * duration)
    return "unknown", 0, 0


def _time_range(low, high, pending, rate, streaming):
    if not pending:
        return {"min": 0, "max": 0}
    # The measured payload rate already includes ordinary per-file overhead.
    # For short clips, allow a minimum cost per recording plus connection setup.
    # The initial streaming range corresponds to 10–50 decimal MB/s for large files.
    file_cost = pending * (0.010 if streaming else 0.150)
    return {
        "min": max(1, math.floor(0.1 + max(low / rate, file_cost) / 2)),
        "max": math.ceil(0.5 + max(high / rate, file_cost) * 2.5),
    }


def _format_bytes(value):
    for scale, label in ((10**9, "GB"), (10**6, "MB"), (1000, "kB"), (1, "B")):
        if value >= scale or scale == 1:
            number = f"{value / scale:.2f}".rstrip("0").rstrip(".")
            return f"{number} {label}"


def _format_time(seconds):
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        minutes, rest = divmod(seconds, 60)
        return f"{minutes} min" + (f" {rest} s" if rest else "")
    hours, minutes = divmod(math.ceil(seconds / 60), 60)
    return f"{hours} h" + (f" {minutes} min" if minutes else "")


def _span(low, high, formatter):
    start, end = formatter(low), formatter(high)
    return start if start == end else f"{start}–{end}"


def _description(cached, pending, low, high, eta, basis, enough, rate_source):
    if not pending:
        return f"{cached} cached. No audio to download."
    message = f"{pending} pending, {cached} cached. "
    if eta is None:
        message += f"Audio size and time unknown. Recordings without size or duration: {basis['unknown']}."
    else:
        size = _span(low, high, _format_bytes)
        time = _span(eta["min"], eta["max"], _format_time)
        source = {"measured": "recent speed", "configured": "configured speed", "default": "assumed speed"}
        message += f"Audio only: about {size}, {time} at {source[rate_source]}. Network and clip length affect timing."
    if basis["duration"]:
        message += " Based on 32–64 kbps AAC. WAV files can be larger."
    if enough is False:
        message += " Insufficient free space for all audio. Choose on-demand or free up space."
    elif enough is None:
        message += " Check available space before downloading all audio."
    return message


def plan_audio(app, assets, *, streaming, source_device_id, verified=None):
    """Estimate additional audio bytes and time. Text, indexing and later requests are separate."""
    previous = app.metadata().get("sourceDeviceID")
    basis = {"exact": 0, "phoneEstimate": 0, "duration": 0, "unknown": 0}
    cached = cached_bytes = resumable = known = low = high = 0
    for number, asset in enumerate(assets):
        if number % 100 == 0:
            report("Checking local audio copies", number, len(assets), "assets")
        if previous and previous == source_device_id:
            asset = _prepared(app, asset)
        reason, small, large = _size(asset)
        if reason == "exact" and (not previous or previous == source_device_id):
            target, _ = audio_paths(app.root, asset)
            if (target is not None and not target.parent.is_symlink()
                    and _matches(target, small, asset["sha256"], verified)):
                cached += 1
                cached_bytes += small
                continue
            partial = resumable_offset(app.root, asset)
            resumable += partial
            small -= partial
            large -= partial
        basis[reason] += 1
        if reason == "exact":
            known += small
        low += small
        high += large

    pending = sum(basis.values())
    rate, rate_source = _rate(app, streaming, source_device_id)
    try:
        folder = app.root / "audio"
        free = shutil.disk_usage(folder if folder.is_dir() else app.root).free
    except OSError:
        free = None
    if not pending:
        enough = True
    elif free is None:
        enough = None
    elif free < low:
        enough = False
    elif basis["unknown"] or free < high:
        enough = None
    else:
        enough = True

    unknown = basis["unknown"] > 0
    remaining = None if unknown else (low + high) // 2
    eta = None if unknown else _time_range(low, high, pending, rate, streaming)
    message = _description(cached, pending, low, high, eta, basis, enough, rate_source)
    return {
        "total": pending + cached, "cached": cached, "pending": pending,
        "cachedBytes": cached_bytes, "resumableBytes": resumable,
        "knownBytes": known, "estimatedBytes": remaining,
        "estimatedBytesRange": None if unknown else {"min": low, "max": high},
        "sizeBasis": basis, "unknownAssets": basis["unknown"],
        "estimatedSeconds": eta, "bytesPerSecond": rate, "rateSource": rate_source,
        "freeBytes": free, "diskSpaceSufficient": enough, "message": message,
        "default": "all",
        "choices": [
            {"choice": "all", "detail": "Download all missing audio and reuse verified local files.",
             "estimatedBytes": remaining, "estimatedSeconds": eta},
            {"choice": "on-demand", "detail": "Sync text and the catalogue. Download recordings only as needed.",
             "estimatedBytes": 0, "estimatedSeconds": {"min": 0, "max": 0}},
        ],
    }
