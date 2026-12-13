"""A desktop audio decision is specific to one verified, read-only phone snapshot."""

import re
import sqlite3
import subprocess
import sys
import time

from audio_plan import cache_intact, plan_audio
from data_root import DecisionRequired
from progress import report


def _question(plan):
    if plan["diskSpaceSufficient"] is False:
        return "Sync text and defer audio [on-demand], or cancel and free up space?"
    return ("Sync text and download all missing audio [all, default], "
            "or sync text and fetch recordings later [on-demand]?")


def _answer(plan):
    print(plan["message"], file=sys.stderr)
    print(_question(plan), file=sys.stderr)
    options = "on-demand / cancel" if plan["diskSpaceSufficient"] is False else "Enter for all / on-demand / cancel"
    print(options + " > ", end="", file=sys.stderr, flush=True)
    try:
        line = sys.stdin.readline()
    except (EOFError, TimeoutError, KeyboardInterrupt):
        raise ValueError("audio_sync_cancelled") from None
    if line.endswith("\n"):
        choice = "all" if line in ("\n", "\r\n") else line.strip().lower()
        if choice == "on-demand" or (choice == "all" and plan["diskSpaceSufficient"] is not False):
            return choice
    # A closed terminal or an unrecognized answer is never an implicit Enter.
    raise ValueError("audio_sync_cancelled")


def _approved_status(app, expected):
    # A phone's snapshot identity covers source device, authorization scope,
    # records and audio catalogue. Never prepare a different snapshot on retry.
    status = app.request({"op": "status"})
    if (status.get("snapshot") != expected or status.get("access") != "text-and-audio-read-only"
            or status.get("snapshotState", "ready") != "ready"):
        raise ValueError("snapshot_changed")
    return status


def _preview(app, status, verified):
    capabilities = status.get("capabilities", {})
    token = status.pop("lease", None)
    try:
        app.validate_status(status)
    except ValueError:
        if token is not None:
            feedback = isinstance(capabilities, dict) and capabilities.get("audioFeedbackV1") is True
            app.release_snapshot_lease(token, "preview" if feedback else None)
        raise
    with app.snapshot_access(status["snapshot"], capabilities, prepared_lease=token, preview=True):
        assets = app.fetch_assets(status, preview=True)
    # Do not retain the phone's lease while hashing local copies or waiting for input.
    return assets, plan_audio(app, assets, streaming=app.supports_stream(status),
                              source_device_id=status["sourceDeviceID"], verified=verified)


def _sync_all(app, status, mode, assets, plan, verified):
    result = app.sync(mode=mode, prepared=status, asset_rows=assets)
    # SQLite has committed. Preserve its result even if the subsequent download fails.
    summary = {
        "requested": plan["total"], "downloaded": 0, "cached": plan["cached"],
        "bytesDownloaded": 0, "remaining": plan["pending"], "failed": [], "stopped": None,
        "complete": not plan["pending"], "seconds": 0, "transport": "cache",
    }
    try:
        if plan["pending"]:
            metadata = app.metadata()
            if any(metadata.get(k) != status[k] for k in ("snapshot", "sourceDeviceID", "access")):
                raise ValueError("snapshot_changed")
            summary = app.audio_batch(verified=verified)
        elif not cache_intact(verified):
            # No download was approved in the all-cached path. A user can still
            # move files while we maintain the text library under the profile lock.
            plan = plan_audio(app, assets, streaming=app.supports_stream(status),
                              source_device_id=status["sourceDeviceID"], verified=verified)
            if plan["pending"]:
                summary.update(complete=False, cached=plan["cached"], remaining=plan["pending"],
                               stopped="audio_cache_changed",
                               hint="Local audio changed during sync. Run sync again to review missing recordings.")
    except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        summary["complete"] = False
        summary["stopped"] = str(error) if isinstance(error, ValueError) else type(error).__name__
    result.update(audioMode="all", audioPlan=plan, audio=summary,
                  audioDownloaded=summary["downloaded"] > 0,
                  complete=summary["complete"] and result["libraryStatus"] == "ready")
    return result


def sync_workflow(app, *, mode="incremental", audio=None, expected_snapshot=None, interactive=False):
    """Preview missing audio before transferring any text bodies or recordings.

    Agents get a DecisionRequired response and resume with the approved snapshot.
    Direct callers that have already obtained the user's choice can specify audio.
    """
    if mode not in ("incremental", "full"):
        raise ValueError("invalid_sync_mode")
    if audio not in (None, "all", "on-demand"):
        raise ValueError("invalid_audio_mode")
    if expected_snapshot is not None and not re.fullmatch("[0-9a-f]{64}", expected_snapshot):
        raise ValueError("invalid_snapshot_identity")

    with app.operation_lock:
        started = time.perf_counter()
        report("Checking phone status", force=True)
        status = (_approved_status(app, expected_snapshot) if expected_snapshot is not None
                  else app.prepared_status())
        if audio == "on-demand" or status.get("access") != "text-and-audio-read-only":
            elapsed = time.perf_counter() - started
            result = app.sync(mode=mode, prepared=status)
            if status["access"] == "text-and-audio-read-only":
                result["audioMode"] = "on-demand"
            result["preflightSeconds"] = round(elapsed, 3)
            return result

        # Verification results never cross a prompt, process, or profile lock.
        verified = {}
        assets, plan = _preview(app, status, verified)
        elapsed = time.perf_counter() - started
        if not plan["pending"] or (audio == "all" and plan["diskSpaceSufficient"] is not False):
            result = _sync_all(app, status, mode, assets, plan, verified)
            result["preflightSeconds"] = round(elapsed, 3)
            return result

        if not interactive or audio is not None:
            details = dict(plan, message=plan["message"] + " " + _question(plan))
            raise DecisionRequired("audio_sync_choice", snapshot=status["snapshot"],
                                   preflightSeconds=round(elapsed, 3), **details)

    # Release the profile lock as well. Re-check identity, cache and free space
    # on returning from the terminal just as we do for the two-command flow.
    answer = _answer(plan)
    return sync_workflow(app, mode=mode, audio=answer, expected_snapshot=status["snapshot"])
