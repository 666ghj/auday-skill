"""Verified file boundaries and compatibility for the binary batch path."""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from test_audio_transfer import SyntheticPhone
import auday
import audio_stream
from audio_plan import audio_paths


def frame(message):
    raw = json.dumps(message).encode()
    return struct.pack(">I", len(raw)) + raw


class StreamTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.phone = SyntheticPhone({"a": b"A" * 9001, "b": b"B" * 8000}, leases=True)
        self.releases = []
        self.sent = []
        self.progress = []
        self.progress_capability = False
        self.data = lambda i, part: part
        self.modify = lambda header: header
        self.done = frame
        self.fatal = None
        self.app = auday.Auday(directory.name, transport=self.control)
        self.addCleanup(self.app.close)
        self.enterContext(patch.dict(os.environ, {"AUDAY_PROGRESS": "0"}))
        self.enterContext(patch.object(auday, "bridge_command", return_value=["test"]))
        self.enterContext(patch.object(audio_stream, "open_stream", self.stream))
        self.app.sync()
        self.app.transport = None
        self.app.config = lambda: {}

        class Bridge:
            def request(_, config, timeout):
                return json.dumps(self.control(config["request"]))

            def close(_, wait):
                pass

        self.app.link = Bridge()
        self.releases.clear()

    def control(self, request):
        if request["op"] == "releaseSnapshot":
            self.releases.append(request.get("syncResult"))
        result = self.phone(request)
        if "capabilities" in result:
            result["capabilities"].update(audioStreamV1=True, audioFeedbackV1=True)
            if self.progress_capability:
                result["capabilities"]["syncProgressV1"] = self.progress_capability
        return result

    @contextmanager
    def stream(self, cmd, config, request):
        self.assertEqual(request["op"], "audioStream")
        self.assertEqual(request["lease"], self.app.snapshot_lease["lease"])
        self.assertEqual(request["snapshot"], self.phone.snapshot)
        self.sent.append(request["items"])
        self.progress.append(request.get("syncProgress"))
        base = dict(ok=True, sourceDeviceID="synthetic-phone", snapshot=self.phone.snapshot)
        if self.fatal:
            yield io.BytesIO(frame(dict(ok=False, error=self.fatal)))
            return
        buf = io.BytesIO()
        for item in request["items"]:
            key, offset = item["id"], item["offset"]
            if key in self.phone.unavailable:
                buf.write(frame(dict(ok=False, id=key, error="audio_unavailable")))
                continue
            descriptor = self.phone({"op": "prepareAudio", "id": key})["asset"]
            buf.write(frame(self.modify(dict(base, offset=offset, asset=descriptor))))
            buf.write(self.data(key, self.phone.bodies[key][offset:]))
        buf.write(self.done(dict(base, complete=True, count=len(request["items"]))))
        buf.seek(0)
        yield buf

    def stored(self, identity):
        return json.loads(self.app.db.execute("SELECT body FROM assets WHERE id=?", (identity,)).fetchone()[0])

    def test_single_reuses_original_cache_path_and_stays_offline(self):
        item = self.app.audio("a")
        self.assertEqual(self.progress, [None])
        self.assertEqual(self.releases, ["audioSaved"])
        self.assertFalse(item["cacheHit"])
        file = Path(item["path"])
        self.assertEqual(file.read_bytes(), self.phone.bodies["a"])
        self.assertEqual(json.loads(file.with_suffix(".asset.json").read_text()), self.stored("a"))
        self.phone.offline = True
        self.assertTrue(self.app.audio("a")["cacheHit"])
        self.assertEqual(len(self.sent), 1)

    def test_progress_excludes_verified_cache_and_counts_failed_files_in_previous_batches(self):
        self.progress_capability = True
        self.phone.bodies.update({f"c{i:02d}": b"clip" for i in range(65)})
        self.app.sync(mode="full")
        self.app.audio("a")
        self.assertEqual(self.progress, [{"completed": 0, "total": 1}])
        self.progress.clear()
        self.phone.unavailable.add("b")
        result = self.app.audio_batch()
        self.assertEqual(result["downloaded"], 65)
        self.assertEqual(result["failed"], [{"id": "b", "error": "audio_unavailable"}])
        self.assertEqual(self.progress, [{"completed": 0, "total": 66}, {"completed": 64, "total": 66}])
        self.assertEqual(self.releases[-1], "audioPartial")

    def test_stream_resume_rechecks_prefix_and_never_publishes_a_truncation(self):
        self.done = lambda _: b""
        self.data = lambda key, data: data[:500] if key == "b" else data
        result = self.app.audio_batch()
        self.assertFalse(result["complete"])
        self.assertEqual((result["downloaded"], result["remaining"]), (1, 1))
        self.assertEqual(self.releases, ["audioPartial"])
        final, partial = audio_paths(self.app.root, self.stored("b"))
        self.assertFalse(final.exists())
        self.assertEqual(partial.stat().st_size, 500)
        self.done = frame
        self.data = lambda key, data: data
        result = self.app.audio_batch()
        self.assertEqual(result["bytesDownloaded"], 7500)
        self.assertEqual(self.sent[-1], [{"id": "b", "offset": 500, "sha256": self.stored("b")["sha256"]}])
        self.assertEqual(self.releases[-1], "audioSaved")
        self.assertEqual(final.read_bytes(), self.phone.bodies["b"])

    def allow_resume_probe(self, **changes):
        control = self.control
        self.probes = []

        def respond(request):
            result = control(request)
            if request["op"] == "status" and "lease" in request:
                self.probes.append(request)
                result.update(lease=request["lease"], snapshotState="ready")
                result.update(changes)
            return result
        self.control = respond

    def test_interrupted_stream_reuses_verified_files_and_resumes_the_first_missing_byte(self):
        self.progress_capability = True
        self.app.sync()
        self.releases.clear()
        self.allow_resume_probe()
        self.done = lambda end: b"" if len(self.sent) == 1 else frame(end)
        self.data = lambda key, data: data[:500] if key == "b" and len(self.sent) == 1 else data
        result = self.app.audio_batch()
        self.assertTrue(result["complete"], result)
        self.assertEqual(result["bytesDownloaded"], 17001)
        self.assertEqual(result["streamRetries"], 1)
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.releases, ["audioSaved"])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1], [{"id": "b", "offset": 500, "sha256": self.stored("b")["sha256"]}])
        self.assertEqual(self.progress[1], {"completed": 1, "total": 2})
        self.assertEqual(audio_paths(self.app.root, self.stored("b"))[0].read_bytes(), self.phone.bodies["b"])

    def test_only_one_retry_is_allowed_when_the_link_keeps_dropping(self):
        self.allow_resume_probe()
        self.done = lambda end: b""
        self.data = lambda _, data: data[:200]
        result = self.app.audio_batch(["a"])
        self.assertFalse(result["complete"])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.releases, ["audioFailed"])
        self.assertEqual(audio_paths(self.app.root, self.stored("a"))[1].stat().st_size, 400)

    def test_changed_lease_or_access_does_not_authorize_a_stream_retry(self):
        self.done = lambda end: b""
        self.data = lambda _, data: data[:50]
        for change in ({"access": "text-only-read-only"}, {"lease": "changed"},
                       {"sourceDeviceID": "other"}, {"snapshot": "a" * 64}, {"snapshotState": "idle"}):
            with self.subTest(change=change):
                self.allow_resume_probe(**change)
                self.sent.clear()
                self.assertFalse(self.app.audio_batch(["b"])["complete"])
                self.assertEqual(len(self.sent), 1)
                self.control = type(self).control.__get__(self)

    def test_bad_hash_is_isolated_and_can_be_retried(self):
        self.data = lambda key, data: data if key == "b" else b"X" * len(data)
        result = self.app.audio_batch()
        self.assertEqual(result["failed"], [{"id": "a", "error": "audio_hash_mismatch"}])
        self.assertEqual((result["downloaded"], result["complete"]), (1, False))
        self.assertEqual(self.releases[-1], "audioPartial")
        final, partial = audio_paths(self.app.root, self.stored("a"))
        self.assertFalse(final.exists())
        partial.write_bytes(b"X" * 9001)
        self.data = lambda key, data: data
        retry = self.app.audio_batch()
        self.assertTrue(retry["complete"])
        self.assertEqual(self.sent[-1], [{"id": "a", "offset": 0}])
        self.assertEqual(final.read_bytes(), self.phone.bodies["a"])

    def test_failed_assets_are_not_counted_as_verified_and_missing_trailer_cannot_reach_100(self):
        self.phone.unavailable.add("a")
        with patch.dict(os.environ, {"AUDAY_PROGRESS": "1"}), patch("sys.stderr", io.StringIO()) as progress:
            result = self.app.audio_batch(["missing", "a", "b"])
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(len(result["failed"]), 2)
        self.assertIn("Receiving audio files: 0/3", progress.getvalue())
        self.assertIn("Verified audio: 1/3", progress.getvalue())
        self.assertNotIn("100%", progress.getvalue())
        self.assertNotIn("missing", progress.getvalue())

        self.phone.unavailable.clear()
        self.done = lambda end: b""
        with patch.dict(os.environ, {"AUDAY_PROGRESS": "1"}), patch("sys.stderr", io.StringIO()) as progress:
            interrupted = self.app.audio_batch(["a", "b"])
        self.assertFalse(interrupted["complete"])
        self.assertEqual(interrupted["cached"] + interrupted["downloaded"], 2)
        self.assertNotIn("100%", progress.getvalue())
        self.assertIn("Audio transfer incomplete", progress.getvalue())

    def test_asset_error_and_missing_asset_keep_other_files(self):
        self.phone.unavailable.add("a")
        result = self.app.audio_batch(["a", "no-such", "b"])
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(len(result["failed"]), 2)
        self.assertEqual(self.releases[-1], "audioPartial")
        self.assertFalse(self.app.audio_batch(["a"])["complete"])
        self.assertEqual(self.releases[-1], "audioFailed")

    def test_protocol_error_never_falls_back_or_overwrites_a_cache_entry(self):
        for change in ({"sourceDeviceID": "foreign"}, {"snapshot": "wrong"}, {"offset": 1},
                       {"offset": False}, {"asset": {"id": "other"}}, {"ok": 1}):
            with self.subTest(change=change):
                self.modify = lambda header: {**header, **change}
                self.assertFalse(self.app.audio_batch(["a"])["complete"])
                self.assertEqual(self.releases[-1], "audioFailed")
                self.assertFalse(self.phone.audio_lengths)
                self.assertNotIn("sha256", self.stored("a"))

    def test_end_marker_is_required_even_after_complete_file(self):
        self.done = lambda end: frame(dict(end, count=3))
        partial = self.app.audio_batch(["a"])
        self.assertEqual(partial["stopped"], "invalid_audio_stream_end")
        self.assertFalse(partial["complete"])
        self.assertNotEqual(self.releases[-1], "audioSaved")
        self.done = lambda end: b""
        self.assertEqual(self.app.audio_batch(["b"])["stopped"], "audio_stream_interrupted")

    def test_unknown_stream_after_phone_downgrade_uses_existing_lease(self):
        self.fatal = "read_only_operation_not_supported"
        self.phone.calls.clear()
        result = self.app.audio_batch()
        self.assertEqual(result["transport"], "chunks")
        self.assertTrue(result["complete"])
        self.assertEqual(self.phone.calls.count("acquireSnapshot"), 1)
        self.assertEqual(self.phone.calls.count("releaseSnapshot"), 1)

    def test_refused_scope_does_not_retry_via_chunk_protocol(self):
        self.fatal = "audio_access_denied"
        result = self.app.audio_batch()
        self.assertEqual(result["stopped"], "audio_access_denied")
        self.assertEqual(self.phone.audio_lengths, [])

    def test_dead_sidecar_writer_leaves_resumable_verified_audio(self):
        with patch.object(auday, "atomic_json", side_effect=OSError("fixture")):
            self.assertFalse(self.app.audio_batch(["a"])["complete"])
        final, partial = audio_paths(self.app.root, self.stored("a"))
        self.assertTrue(partial.exists())
        self.assertFalse(final.exists())
        self.assertTrue(self.app.audio_batch(["a"])["complete"])
        self.assertEqual(self.sent[-1][0]["offset"], len(self.phone.bodies["a"]))

    def test_reject_bad_frame_length_or_json_before_any_body_read(self):
        for data in (b"", b"\x00"*4, b"\xff"*4, struct.pack(">I", 5)+b"n/a", frame([]), frame({"ok": 1})):
            with self.assertRaises(ValueError):
                audio_stream.header(io.BytesIO(data))


if __name__ == "__main__":
    unittest.main()
