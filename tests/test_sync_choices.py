"""Exercise the CLI's confirmation path with the real local library and synthetic peers."""

import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auday
from auday import Auday
from data_root import DecisionRequired
from sync_choices import sync_workflow
from test_audio_transfer import SyntheticPhone
from test_snapshot_consistency import SnapshotPeer


class SyncChoiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.peer = SnapshotPeer()
        self.app = Auday(folder.name, transport=self.reply)
        self.addCleanup(self.app.close)
        progress = patch.dict(os.environ, {"AUDAY_PROGRESS": "0"})
        progress.start()
        self.addCleanup(progress.stop)

    def reply(self, request):
        response = self.peer(request)
        if "capabilities" in response:
            response["capabilities"].update(syncFeedback=True, audioFeedbackV1=True)
        if request["op"] == "assets":
            response["assets"][0]["estimatedBytes"] = len(self.peer.body(self.peer.snapshot))
        return response

    def decision(self, **kwargs):
        with self.assertRaises(DecisionRequired) as asked:
            sync_workflow(self.app, **kwargs)
        result = asked.exception.payload()
        self.assertTrue(result["needsUserDecision"])
        self.assertEqual(result["error"], "audio_sync_choice")
        self.assertFalse(self.peer.leases)
        self.assertIsNone(self.app.snapshot_lease)
        self.assertEqual(self.app.operation_lock.depth, 0)
        return result

    def use_task_peer(self):
        def peer(request):
            result = self.reply(request)
            result.get("capabilities", {}).update(syncTaskV1=True, syncProgressV1=True)
            return result
        self.app.transport = peer

    def test_task_lease_is_released_only_after_the_confirmed_work(self):
        self.use_task_peer()
        decision = self.decision()
        self.assertEqual(self.peer.calls[-1]["syncResult"], "preview")
        self.peer.calls.clear()
        result = sync_workflow(self.app, audio="all", expected_snapshot=decision["snapshot"])
        self.assertTrue(result["complete"])
        events = [c for c in self.peer.calls if c["op"] == "releaseSnapshot"]
        self.assertEqual([c["syncResult"] for c in events], ["preview", "allSaved"])
        transfer = [c["lease"] for c in self.peer.calls if c["op"] in ("list", "prepareAudio", "audio")]
        self.assertGreaterEqual(len(transfer), 3)
        self.assertEqual(set(transfer), {events[-1]["lease"]})
        self.assertEqual(self.peer.calls[-1], events[-1])
        self.assertFalse(self.peer.leases)
        self.peer.calls.clear()
        self.assertTrue(sync_workflow(self.app)["complete"])
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))
        self.assertEqual(self.peer.calls[-1]["syncResult"], "allSaved")

    def test_text_only_has_a_final_receipt_and_cannot_fetch_audio(self):
        self.use_task_peer()
        respond = self.app.transport
        def text_only(request):
            if request["op"] == "assets":
                return {"ok": True, "snapshot": self.peer.snapshot, "sourceDeviceID": "synthetic-phone",
                        "assets": [], "nextOffset": None}
            result = respond(request)
            if request["op"] in ("status", "prepareSnapshot"):
                result.update(access="text-only-read-only", assetCount=0)
            return result
        self.app.transport = text_only
        result = sync_workflow(self.app, audio="all")
        self.assertTrue(result["complete"])
        self.assertEqual(self.peer.calls[-1]["syncResult"], "textComplete")
        self.assertFalse(any(c["op"] in ("audio", "audioStream", "prepareAudio") for c in self.peer.calls))

    def test_one_failed_audio_item_or_absent_last_frame_cannot_complete_a_job(self):
        self.use_task_peer()
        with patch.object(self.app, "audio_batch", return_value={
                "complete": False, "downloaded": 1, "cached": 0,
                "stopped": "invalid_audio_stream_end", "failed": [], "remaining": 0}):
            result = sync_workflow(self.app, audio="all")
        self.assertFalse(result["complete"])
        self.assertEqual(self.peer.calls[-1]["syncResult"], "audioPartial")
        self.assertFalse(self.peer.leases)

    def test_progress_finishes_only_after_the_selected_audio_and_library(self):
        self.use_task_peer()
        respond = self.app.transport
        feedback = io.StringIO()

        def unavailable(request):
            if request["op"] == "prepareAudio":
                self.assertNotIn("Synchronization complete", feedback.getvalue())
                return {"ok": False, "error": "audio_unavailable"}
            return respond(request)

        with patch.dict(os.environ, {"AUDAY_PROGRESS": "1"}), patch("sys.stderr", feedback):
            self.app.transport = unavailable
            failed = sync_workflow(self.app, audio="all")
            self.assertFalse(failed["complete"])
            self.assertEqual(self.peer.calls[-1]["syncResult"], "audioFailed")
            self.assertNotIn("Synchronization complete", feedback.getvalue())
            self.assertNotIn("Fetching audio assets: 1/1", feedback.getvalue())
            self.assertIn("Verified audio: 0/1", feedback.getvalue())
            self.assertTrue(feedback.getvalue().rstrip().endswith("Synchronization incomplete"))

            self.app.transport = respond
            feedback.seek(0)
            feedback.truncate()
            retried = sync_workflow(self.app, audio="all")
            self.assertTrue(retried["complete"])
            self.assertEqual(self.peer.calls[-1]["syncResult"], "allSaved")
            self.assertIn("Verified audio: 1/1", feedback.getvalue())
            self.assertEqual(feedback.getvalue().count("Synchronization complete"), 1)
            self.assertTrue(feedback.getvalue().rstrip().endswith("Synchronization complete"))

    def test_background_write_failure_preserves_verified_audio_and_can_recover_offline(self):
        import managed_library
        self.use_task_peer()
        apply = managed_library._apply_pending
        def fail(root, *args):
            if (root / ".pending" / "plan.json").exists():
                raise OSError("synthetic failure")
            return apply(root, *args)
        with patch.object(managed_library, "_apply_pending", side_effect=fail), \
                patch.dict(os.environ, {"AUDAY_PROGRESS": "1"}), patch("sys.stderr", io.StringIO()) as progress:
            result = sync_workflow(self.app, audio="all")
        self.assertNotIn("Synchronization complete", progress.getvalue())
        self.assertTrue(progress.getvalue().rstrip().endswith("Synchronization incomplete"))
        self.assertEqual(self.peer.calls[-1]["syncResult"], "filesFailed")
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertFalse(result["complete"])
        with patch.object(self.app, "request", side_effect=AssertionError("offline")):
            self.assertTrue(self.app.library()["recoveredInterruptedUpdate"])
        self.assertTrue(self.app.audio("sample-audio")["cacheHit"])

    def test_on_demand_has_its_own_complete_receipt_without_any_audio(self):
        self.use_task_peer()
        sync_workflow(self.app, audio="on-demand")
        self.assertEqual(self.peer.calls[-1]["syncResult"], "catalogueSaved")
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))

    def text_then_restore_scope(self):
        respond = self.app.transport
        snapshot = self.peer.snapshot

        def text_only(request):
            result = respond(request)
            if request["op"] in ("status", "prepareSnapshot"):
                result.update(access="text-only-read-only", assetCount=0)
            if request["op"] == "assets":
                result.update(assets=[])
            return result

        self.app.transport = text_only
        self.peer.snapshot = "b" * 64
        try:
            for _ in range(2):
                result = sync_workflow(self.app, audio="all")
                self.assertEqual(result["assetCount"], 0)
                self.assertEqual(self.app.assets()["assets"], [])
                with self.assertRaisesRegex(ValueError, "audio_access_denied"):
                    self.app.audio("sample-audio")
        finally:
            self.peer.snapshot = snapshot
            self.app.transport = respond
        self.peer.calls.clear()

    def test_regrant_reuses_only_verified_audio_from_the_reauthorized_catalogue(self):
        self.use_task_peer()
        first = sync_workflow(self.app, audio="all")
        self.assertEqual(first["audio"]["downloaded"], 1)
        saved = self.app.audio("sample-audio")
        self.text_then_restore_scope()
        with closing(Auday(self.app.root.parent, transport=self.app.transport)) as reopened:
            result = sync_workflow(reopened)
            self.assertTrue(result["complete"])
            self.assertEqual(result["audio"]["cached"], 1)
            self.assertEqual(result["audio"]["downloaded"], 0)
            self.assertEqual(reopened.audio("sample-audio")["path"], saved["path"])
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))

    def test_on_demand_regrant_keeps_verified_audio_available_offline(self):
        self.use_task_peer()
        sync_workflow(self.app, audio="all")
        self.text_then_restore_scope()
        sync_workflow(self.app, audio="on-demand")
        with patch.object(self.app, "request", side_effect=AssertionError("offline")):
            self.assertTrue(self.app.audio("sample-audio")["cacheHit"])

    def test_changed_byte_estimate_does_not_invalidate_a_second_regrant(self):
        self.use_task_peer()
        sync_workflow(self.app, audio="all")
        respond = self.app.transport

        def adjusted_estimate(request):
            reply = respond(request)
            if request["op"] == "assets" and reply.get("assets"):
                reply["assets"][0]["estimatedBytes"] += 12
            return reply

        self.app.transport = adjusted_estimate
        for _ in range(2):
            self.text_then_restore_scope()
            result = sync_workflow(self.app, audio="all")
            self.assertEqual(result["audioPlan"]["pending"], 0)
            self.assertEqual(result["audio"]["cached"], 1)
            self.assertEqual(result["audio"]["downloaded"], 0)
            self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))

    def test_failed_regrant_keeps_text_only_scope_and_retry_fingerprints(self):
        self.use_task_peer()
        sync_workflow(self.app, audio="all")
        self.text_then_restore_scope()
        fingerprints = self.app.db.execute("SELECT * FROM audio_fingerprints").fetchall()
        self.assertEqual(len(fingerprints), 1)
        for field in fingerprints[0]:
            self.assertRegex(field, r"^[0-9a-f]{64}$")
        self.app.db.execute("CREATE TEMP TRIGGER fail BEFORE INSERT ON assets "
                            "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            sync_workflow(self.app, audio="all")
        self.assertEqual(self.app.metadata()["access"], "text-only-read-only")
        self.assertEqual(self.app.assets()["assets"], [])
        self.assertEqual(self.app.db.execute("SELECT * FROM audio_fingerprints").fetchall(), fingerprints)
        self.app.db.execute("DROP TRIGGER fail")
        self.assertEqual(sync_workflow(self.app, audio="all")["audio"]["cached"], 1)
        self.assertEqual(self.app.db.execute("SELECT * FROM audio_fingerprints").fetchall(), [])

    def test_regrant_never_counts_changed_or_unverifiable_audio_as_cached(self):
        self.use_task_peer()
        sync_workflow(self.app, audio="all")
        path = Path(self.app.audio("sample-audio")["path"])
        metadata = path.with_suffix(".asset.json")
        original = metadata.read_bytes()
        self.text_then_restore_scope()
        self.peer.snapshot = "c" * 64
        self.assertEqual(self.decision()["pending"], 1)
        self.peer.snapshot = "a" * 64
        metadata.unlink()
        self.assertEqual(self.decision()["pending"], 1)
        altered = json.loads(original)
        altered["timeline"][0]["fileEnd"] = 3600
        metadata.write_text(json.dumps(altered), encoding="utf-8")
        self.assertEqual(self.decision()["pending"], 1)
        metadata.write_bytes(original)
        path.write_bytes(b"X" * path.stat().st_size)
        self.assertEqual(self.decision()["pending"], 1)
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))
        result = sync_workflow(self.app, audio="all")
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertEqual(path.read_bytes(), self.peer.body(self.peer.snapshot))

    def test_failed_file_library_does_not_claim_the_whole_job_finished(self):
        self.use_task_peer()
        with patch.object(self.app, "library", side_effect=OSError("synthetic")):
            result = sync_workflow(self.app, audio="all")
        self.assertFalse(result["complete"])
        self.assertTrue(result["audio"]["complete"])
        self.assertEqual(result["libraryStatus"], "failed")
        self.assertEqual(self.peer.calls[-1]["syncResult"], "filesFailed")
        self.assertNotIn("textSaved", [c.get("syncResult") for c in self.peer.calls])
        self.assertFalse(self.peer.leases)

    def test_file_publication_can_overlap_audio_but_neither_can_finish_the_job_alone(self):
        import managed_library
        self.use_task_peer()
        applying, downloading = threading.Event(), threading.Event()
        apply = managed_library._apply_pending
        download = self.app.audio_batch
        def files(root, *args):
            if (root / ".pending" / "plan.json").is_file():
                applying.set()
                self.assertTrue(downloading.wait(3))
                self.assertNotIn("allSaved", [c.get("syncResult") for c in self.peer.calls])
            return apply(root, *args)
        def audio(**kwargs):
            downloading.set()
            self.assertTrue(applying.wait(3))
            self.assertNotIn("allSaved", [c.get("syncResult") for c in self.peer.calls])
            return download(**kwargs)
        with patch.object(managed_library, "_apply_pending", side_effect=files), \
                patch.object(self.app, "audio_batch", side_effect=audio):
            result = sync_workflow(self.app, audio="all")
        self.assertTrue(result["complete"])
        self.assertIn("overlapSeconds", result["timings"])
        self.assertTrue((self.app.root / "library/manifest.json").is_file())
        self.assertFalse((self.app.root / "library/.pending").exists())
        self.assertEqual(self.peer.calls[-1]["syncResult"], "allSaved")

    def test_cancelled_audio_does_not_announce_complete_or_repeat_the_download(self):
        self.use_task_peer()
        with patch.object(self.app, "audio_batch", side_effect=KeyboardInterrupt) as audio:
            with self.assertRaises(KeyboardInterrupt):
                sync_workflow(self.app, audio="all")
            self.assertEqual(audio.call_count, 1)
        self.assertEqual(self.peer.calls[-1]["syncResult"], "incomplete")
        self.assertFalse(self.peer.leases)
        self.assertEqual(self.app.metadata()["recordCount"], 1)

    def test_preview_reads_only_catalogue_then_uses_approved_snapshot(self):
        decision = self.decision()
        self.assertEqual(decision["default"], "all")
        self.assertIn("all, default", decision["message"])
        self.assertIn("on-demand", decision["message"])
        self.assertEqual([c["choice"] for c in decision["choices"]], ["all", "on-demand"])
        self.assertEqual(decision["snapshot"], self.peer.snapshot)
        self.assertEqual(decision["estimatedBytes"], len(self.peer.body(self.peer.snapshot)))
        self.assertGreater(decision["estimatedSeconds"]["max"], 0)
        self.assertEqual(decision["pending"], 1)
        self.assertNotIn("sample-audio", json.dumps(decision))
        self.assertEqual([c["op"] for c in self.peer.calls],
                         ["status", "prepareSnapshot", "assets", "releaseSnapshot"])
        self.assertEqual([c.get("syncResult") for c in self.peer.calls[-2:]], ["preview", "preview"])
        self.assertFalse(self.app.metadata())
        self.assertFalse((self.app.root / "audio").exists())
        result = sync_workflow(self.app, audio="all", expected_snapshot=decision["snapshot"])
        self.assertEqual(result["audioMode"], "all")
        self.assertTrue(result["complete"])
        self.assertTrue(result["audioDownloaded"])
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertEqual(sum(c["op"] == "prepareSnapshot" for c in self.peer.calls), 1)
        self.assertFalse(self.peer.leases)

    def test_on_demand_for_one_update_does_not_choose_for_later_recordings(self):
        with patch("sys.stdin", io.StringIO("on-demand\n")), patch("sys.stderr", io.StringIO()):
            first = sync_workflow(self.app, interactive=True)
        self.assertEqual(first["audioMode"], "on-demand")
        self.assertFalse(first["audioDownloaded"])
        self.peer.snapshot = "b" * 64
        later = self.decision()
        self.assertEqual(later["snapshot"], "b" * 64)
        self.assertEqual(self.app.metadata()["snapshot"], "a" * 64)
        self.peer.calls.clear()
        next_result = sync_workflow(self.app, audio="on-demand")
        self.assertEqual(next_result["snapshot"], "b" * 64)
        self.assertFalse(next_result["audioDownloaded"])
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))
        self.assertEqual(sum(c["op"] == "prepareSnapshot" for c in self.peer.calls), 1)

    def test_same_size_damaged_catalogue_is_reconciled_before_syncing_all(self):
        self.app.sync()
        stale = {"id": "not-in-preview", "contentRevision": "f" * 64, "preparation": "on-demand"}
        with self.app.db:
            self.app.db.execute("UPDATE assets SET id=?, body=?", (stale["id"], json.dumps(stale)))
        preview = self.decision()
        result = sync_workflow(self.app, audio="all", expected_snapshot=preview["snapshot"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertEqual([r[0] for r in self.app.db.execute("SELECT id FROM assets")], ["sample-audio"])
        self.assertEqual({c["id"] for c in self.peer.calls if c["op"] == "prepareAudio"}, {"sample-audio"})

    def test_empty_catalogue_has_no_question_and_no_audio_request(self):
        self.app.transport = SyntheticPhone({})
        result = sync_workflow(self.app)
        self.assertTrue(result["complete"])
        self.assertEqual(result["audioPlan"]["pending"], 0)
        self.assertEqual(result["audio"]["requested"], 0)
        self.assertFalse(result["audioDownloaded"])

    def test_invalid_preparation_is_released_even_before_reading_the_catalogue(self):
        def malformed(request):
            reply = self.reply(request)
            if request["op"] == "prepareSnapshot":
                reply["recordCount"] = -1
            return reply
        self.app.transport = malformed
        with self.assertRaisesRegex(ValueError, "invalid_snapshot_counts"):
            sync_workflow(self.app)
        self.assertEqual(self.peer.calls[-1].get("syncResult"), "preview")
        self.assertFalse(self.peer.leases)
        self.assertFalse(self.app.metadata())

    def test_cli_redirected_newline_cannot_approve_and_explicit_options_resume(self):
        def invoke(*arguments):
            argv = ["auday.py", "--home", str(self.app.root.parent), "sync", *arguments]
            def client(*args, **kwargs):
                return Auday(*args, transport=self.reply, **kwargs)
            with patch.object(auday, "Auday", side_effect=client), patch("sys.argv", argv), \
                    patch("sys.stdin", io.StringIO("\n")), patch("sys.stdout", new_callable=io.StringIO) as output:
                auday.main()
                return json.loads(output.getvalue())

        (self.app.root / "connection.json").write_text('{"service":"synthetic"}', encoding="utf-8")
        with self.assertRaises(DecisionRequired) as choice:
            invoke()
        snapshot = choice.exception.payload()["snapshot"]
        self.assertFalse(self.app.metadata())
        result = invoke("--audio", "all", "--expected-snapshot", snapshot)
        self.assertEqual(result["audioMode"], "all")
        self.assertTrue(result["audio"]["complete"])
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertEqual(sum(c["op"] == "prepareSnapshot" for c in self.peer.calls), 1)

    def test_on_demand_keeps_text_and_catalogue_without_preparing_audio(self):
        decision = self.decision()
        result = sync_workflow(self.app, mode="full", audio="on-demand", expected_snapshot=decision["snapshot"])
        self.assertEqual(result["audioMode"], "on-demand")
        self.assertEqual(result["recordCount"], 1)
        self.assertEqual(result["assetCount"], 1)
        self.assertEqual(result["requestedMode"], "full")
        self.assertFalse(result["audioDownloaded"])
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))
        self.assertFalse(self.peer.leases)

    def test_only_an_explicit_return_is_the_interactive_default(self):
        with patch("sys.stdin", io.StringIO("\n")), patch("sys.stderr", new_callable=io.StringIO) as terminal:
            result = sync_workflow(self.app, interactive=True)
        self.assertIn("on-demand", terminal.getvalue())
        self.assertIn("all", terminal.getvalue())
        self.assertIn("Audio only", terminal.getvalue())
        self.assertEqual(result["audioMode"], "all")
        self.assertTrue(result["audioDownloaded"])
        self.assertFalse(self.peer.leases)

    def test_no_choice_on_eof_cancel_timeout_or_invalid_input(self):
        for answer in ("", "cancel\n", "invalid\n", " ", "  \n", "all", TimeoutError()):
            with self.subTest(answer=answer), patch("sys.stdin") as source, patch("sys.stderr", io.StringIO()):
                if isinstance(answer, Exception):
                    source.readline.side_effect = answer
                else:
                    source.readline.return_value = answer
                with self.assertRaises(ValueError):
                    sync_workflow(self.app, interactive=True)
                self.assertFalse(self.peer.leases)
                self.assertFalse(self.app.metadata())
        self.assertTrue(all(c["op"] in ("status", "prepareSnapshot", "assets", "releaseSnapshot")
                            for c in self.peer.calls))

    def test_prompt_releases_lease_and_lock_and_rechecks_after_user_wait(self):
        def choose():
            self.assertFalse(self.peer.leases)
            self.assertEqual(self.app.operation_lock.depth, 0)
            self.peer.snapshot = "c" * 64
            return "\n"

        with patch("sys.stdin") as terminal, patch("sys.stderr", io.StringIO()):
            terminal.readline.side_effect = choose
            with self.assertRaisesRegex(ValueError, "snapshot_changed"):
                sync_workflow(self.app, interactive=True)
        self.assertFalse(self.app.metadata())

    def test_stale_confirmation_cannot_authorize_a_new_snapshot_or_scope(self):
        decision = self.decision()
        self.peer.calls.clear()
        for change in ({"snapshot": "b" * 64}, {"snapshot": None, "snapshotState": "idle"},
                       {"snapshotState": "failed"}, {"access": "text-only-read-only", "assetCount": 0}):
            with self.subTest(change=change):
                self.peer.after_status = lambda result, _: {**result, **change}
                with self.assertRaisesRegex(ValueError, "snapshot_changed"):
                    sync_workflow(self.app, audio="all", expected_snapshot=decision["snapshot"])
        self.assertTrue(all(c["op"] == "status" for c in self.peer.calls))
        self.assertFalse(self.app.metadata())

    def test_text_only_scope_never_requests_recordings(self):
        def no_assets(request):
            response = self.reply(request)
            if request["op"] in ("status", "prepareSnapshot"):
                response.update(access="text-only-read-only", assetCount=0)
            elif request["op"] == "assets":
                response["assets"] = []
            return response
        self.app.transport = no_assets
        for choice in (None, "all", "on-demand"):
            result = sync_workflow(self.app, audio=choice)
            self.assertEqual(result["access"], "text-only-read-only")
            self.assertFalse(result["audioDownloaded"])
            self.assertEqual(result["recordCount"], 1)
        self.assertFalse(self.peer.leases)
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))

    def test_already_verified_audio_does_not_prompt_or_download(self):
        sync_workflow(self.app, audio="all")
        self.peer.calls.clear()
        result = sync_workflow(self.app)
        self.assertEqual(result["audio"]["cached"], 1)
        self.assertTrue(result["complete"])
        self.assertFalse(result["audioDownloaded"])
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio") for c in self.peer.calls))

    def test_previously_cached_file_can_disappear_during_library_publication(self):
        sync_workflow(self.app, audio="all")
        item = self.app.audio("sample-audio")
        target = Path(item["path"])
        original = self.app.library
        self.peer.calls.clear()

        def publish(*args, **kwargs):
            result = original(*args, **kwargs)
            target.unlink()
            return result

        with patch.object(self.app, "library", side_effect=publish):
            result = sync_workflow(self.app)
        self.assertFalse(result["complete"])
        self.assertFalse(result["audio"]["complete"])
        self.assertEqual(result["audio"]["remaining"], 1)
        self.assertEqual(result["audio"]["cached"], 0)
        self.assertEqual(result["audio"]["stopped"], "audio_cache_changed")
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio", "audioStream") for c in self.peer.calls))
        self.assertEqual(self.app.read("sample-record")["record"]["text"], "a")
        self.assertEqual(self.decision()["pending"], 1)

    def test_all_cached_rechecks_a_replacement_without_double_hashing_unchanged_files(self):
        sync_workflow(self.app, audio="all")
        item = self.app.audio("sample-audio")
        target = Path(item["path"])
        other = target.with_suffix(".replacement")
        other.write_bytes(b"!" * target.stat().st_size)
        original = self.app.library
        self.peer.calls.clear()

        def publish(*args, **kwargs):
            result = original(*args, **kwargs)
            other.replace(target)
            return result

        with patch.object(self.app, "library", side_effect=publish):
            changed = sync_workflow(self.app)
        self.assertEqual(changed["audio"]["stopped"], "audio_cache_changed")
        self.assertEqual(changed["audioPlan"]["pending"], 1)
        self.assertFalse(any(c["op"] in ("prepareAudio", "audio", "audioStream") for c in self.peer.calls))
        self.assertTrue(sync_workflow(self.app, audio="all")["complete"])
        from hashlib import file_digest
        with patch("audio_plan.hashlib.file_digest", wraps=file_digest) as digest:
            self.assertTrue(sync_workflow(self.app)["complete"])
        self.assertEqual(digest.call_count, 1)

    def test_cache_recheck_error_keeps_the_committed_text_result(self):
        sync_workflow(self.app, audio="all")
        with patch("sync_choices.cache_intact", side_effect=OSError("private path")):
            result = sync_workflow(self.app)
        self.assertFalse(result["complete"])
        self.assertFalse(result["audio"]["complete"])
        self.assertEqual(result["audio"]["stopped"], "OSError")
        self.assertNotIn("private path", json.dumps(result))
        self.assertEqual(result["libraryStatus"], "ready")
        self.assertEqual(result["recordCount"], 1)

    def test_preview_does_not_send_new_fields_to_legacy_phones(self):
        for leases in (True, False):
            with self.subTest(leases=leases):
                self.peer = SnapshotPeer(leases=leases)
                self.app.transport = self.peer
                decision = self.decision()
                self.assertIsNone(decision["estimatedSeconds"])
                self.assertTrue(all("syncResult" not in c for c in self.peer.calls))

    def test_bad_catalogue_releases_preview_without_committing_text(self):
        def bad(request):
            response = self.reply(request)
            if request["op"] == "assets":
                response["assets"] = []
            return response
        self.app.transport = bad
        with self.assertRaises(ValueError):
            sync_workflow(self.app)
        self.assertFalse(self.peer.leases)
        self.assertFalse(self.app.metadata())
        self.assertFalse(any(c["op"] in ("list", "audio") for c in self.peer.calls))

    def test_insufficient_space_never_silently_selects_either_choice(self):
        with patch("audio_plan.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with patch("sys.stdin", io.StringIO("\n")), patch("sys.stderr", io.StringIO()):
                with self.assertRaisesRegex(ValueError, "audio_sync_cancelled"):
                    sync_workflow(self.app, interactive=True)
            result = self.decision(audio="all")
            self.assertFalse(result["diskSpaceSufficient"])
            self.assertIn("free up space", result["message"])
            self.assertFalse(self.app.metadata())
            result = sync_workflow(self.app, audio="on-demand", expected_snapshot=result["snapshot"])
            self.assertEqual(result["audioMode"], "on-demand")

    def test_failed_audio_cannot_hide_a_successful_text_commit(self):
        def fail_audio(request):
            if request["op"] == "prepareAudio":
                return {"ok": False, "error": "audio_unavailable"}
            return self.reply(request)

        self.app.transport = fail_audio
        result = sync_workflow(self.app, audio="all")
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["audio"]["failed"]), 1)
        self.assertEqual(self.app.read("sample-record")["record"]["text"], "a")
        self.assertFalse(self.peer.leases)

    def test_legacy_phone_partial_success_and_explicit_retry(self):
        phone = SyntheticPhone({"one": b"one", "two": b"two"})
        phone.unavailable.add("one")
        self.app.transport = phone
        decision = self.decision()
        self.assertIsNone(decision["estimatedBytes"])
        result = sync_workflow(self.app, audio="all", expected_snapshot=decision["snapshot"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertTrue(result["audioDownloaded"])
        phone.unavailable.clear()
        result = sync_workflow(self.app, audio="all")
        self.assertTrue(result["complete"])
        self.assertEqual(result["audio"]["downloaded"], 1)
        self.assertEqual(result["audio"]["cached"], 1)

    def test_audio_exception_preserves_text_summary(self):
        with patch.object(self.app, "audio_batch", side_effect=OSError("synthetic private path")):
            result = sync_workflow(self.app, audio="all")
        self.assertFalse(result["complete"])
        self.assertEqual(result["audio"]["stopped"], "OSError")
        self.assertNotIn("synthetic private", json.dumps(result))
        self.assertEqual(self.app.metadata()["snapshot"], self.peer.snapshot)
        self.assertEqual(result["recordCount"], 1)


if __name__ == "__main__":
    unittest.main()
