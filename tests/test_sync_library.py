"""The durable file view is a recoverable stage after a verified source sync."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auday import Auday
from test_incremental_sync import IncrementalPeer, record


class SyncLibraryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="auday-sync-library-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.peer = IncrementalPeer([record("stable"), record("removed")])
        self.app = Auday(temporary.name, transport=self.peer)
        self.addCleanup(self.app.close)
        progress = patch.dict(os.environ, {"AUDAY_PROGRESS": "0"})
        progress.start()
        self.addCleanup(progress.stop)

    def manifest(self):
        return json.loads((self.app.root / "library" / "manifest.json").read_text(encoding="utf-8"))

    def sync_with_clock(self, *, enabled=True, fail_phone=False, fail_library=False, fast=False, latency=0):
        self.peer.publish([record(str(i)) for i in range(10)])
        clock = [0]

        def negotiate(request, reply):
            if "capabilities" in reply:
                reply["capabilities"].update(syncProgressV1=enabled, syncFeedback=True)
            if request["op"] == "status" and "syncProgress" in request:
                if fail_phone:
                    raise OSError("synthetic disconnect")
                clock[0] += latency

        def publish(*args, progress, **kwargs):
            self.assertEqual(bool(self.peer.leases), enabled)
            self.assertEqual(kwargs.get("publishing") is not None, enabled)
            for elapsed, completed in [(0, 0), (0.6, 1), (1.5, 2), (2, 3), (3.1, 4), (5, 10)]:
                clock[0] = elapsed / 10 if fast else elapsed
                progress("Synthetic stage", completed=completed, total=10, unit="records")
            if fail_phone:
                kwargs["publishing"]()
            if fail_library:
                raise OSError("synthetic file failure")
            return {}

        self.peer.mutate = negotiate
        self.peer.reset_observations()
        with patch("managed_library.maintain_library", side_effect=publish), \
                patch("auday.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.app, "request", wraps=self.app.request) as requests:
            result = self.app.sync()
        self.assertEqual(requests.call_args.kwargs.get("timeout", 15), 2 if enabled else 15)
        self.assertFalse(self.peer.leases)
        release = self.peer.calls[-1]
        self.assertEqual(release["op"], "releaseSnapshot")
        self.assertEqual(release["syncResult"], "textSaved")
        updates = [call for call in self.peer.calls if call["op"] == "status" and "syncProgress" in call]
        for call in updates:
            self.assertEqual(set(call), {"op", "snapshot", "lease", "syncProgress"})
            self.assertEqual(call["snapshot"], result["snapshot"])
            self.assertEqual(call["lease"], release["lease"])
        return result["libraryStatus"], [call["syncProgress"] for call in updates]

    def test_library_progress_is_throttled_and_never_reports_commit(self):
        status, updates = self.sync_with_clock()
        self.assertEqual(status, "ready")
        self.assertEqual(updates, [{"completed": 2, "total": 10}, {"completed": 4, "total": 10}])
        with patch.object(self.app, "request", side_effect=AssertionError("offline means no phone")):
            self.assertEqual(self.app.library()["recordCount"], 10)

    def test_fast_and_legacy_library_publication_send_no_updates(self):
        self.assertEqual(self.sync_with_clock(fast=True), ("ready", []))
        self.assertEqual(self.sync_with_clock(enabled=False), ("ready", []))

    def test_progress_failure_stops_updates_without_affecting_sync_or_files(self):
        self.assertEqual(self.sync_with_clock(fail_phone=True), ("ready", [{"completed": 2, "total": 10}]))

    def test_slow_link_extends_the_interval_between_updates(self):
        self.assertEqual(self.sync_with_clock(latency=0.3), ("ready", [{"completed": 2, "total": 10}]))

    def test_publishing_reuses_the_record_rate_limit_with_a_ten_second_cap(self):
        now = [0]

        def reply(request, response):
            response.get("capabilities", {}).update(syncProgressV1=True, syncFeedback=True)
            if request["op"] == "status" and "syncProgress" in request:
                now[0] += 1.5

        def publish(*args, progress, publishing, **kwargs):
            now[0] = 2
            progress("Synthetic stage", completed=1, total=2, unit="records")
            now[0] = 13.4
            publishing()
            now[0] = 13.5
            publishing()
            return {}

        self.peer.mutate = reply
        with patch("managed_library.maintain_library", side_effect=publish), \
                patch("auday.time.monotonic", side_effect=lambda: now[0]):
            self.app.sync()
        self.assertEqual([call["syncProgress"] for call in self.peer.calls
                          if call["op"] == "status" and "syncProgress" in call],
                         [{"completed": 1, "total": 2}, {"phase": "publishing"}])

    def test_file_failure_after_progress_still_acknowledges_committed_text(self):
        self.assertEqual(self.sync_with_clock(fail_library=True)[0], "failed")

    def test_long_publication_reports_activity_during_validation_writes_and_cleanup(self):
        self.peer.publish([record(str(i)) for i in range(12)])
        root = self.app.root / "library"
        updates = []
        elapsed = 0

        def clock():
            nonlocal elapsed
            if (root / ".pending" / "plan.json").exists():
                elapsed += 0.5
            return elapsed

        def observe(request, reply):
            reply.get("capabilities", {}).update(syncProgressV1=True, syncFeedback=True)
            if request["op"] == "status" and "syncProgress" in request:
                self.assertEqual(request["syncProgress"], {"phase": "publishing"})
                self.assertEqual(request["snapshot"], self.peer.leases[request["lease"]])
                phase = ("cleanup" if (root / "manifest.json").exists() else
                         "writes" if (root / "records").exists() else "validation")
                updates.append((elapsed, phase))

        self.peer.mutate = observe
        with patch("auday.time.monotonic", side_effect=clock), patch("auday.report") as report:
            result = self.app.sync()
        self.assertEqual(result["libraryStatus"], "ready")
        self.assertEqual(self.manifest()["recordCount"], 12)
        self.assertEqual({phase for _, phase in updates}, {"validation", "writes", "cleanup"})
        self.assertTrue(all(b - a >= 1.5 for (a, _), (b, _) in zip(updates, updates[1:])))
        self.assertEqual(self.peer.calls[-1]["syncResult"], "textSaved")
        self.assertFalse((root / ".pending").exists())
        self.assertEqual(sum(call.args[0] == "Maintaining readable library" for call in report.call_args_list), 13)

    def test_interrupted_publication_can_resume_offline_after_progress(self):
        def interrupt(request, reply):
            reply.get("capabilities", {}).update(syncProgressV1=True, syncFeedback=True)
            if request.get("syncProgress") == {"phase": "publishing"}:
                raise KeyboardInterrupt

        self.peer.mutate = interrupt
        plan = self.app.root / "library" / ".pending" / "plan.json"
        with patch("auday.time.monotonic", side_effect=lambda: 5 if plan.exists() else 0):
            with self.assertRaises(KeyboardInterrupt):
                self.app.sync()
        self.assertTrue(plan.exists())
        self.assertFalse(self.peer.leases)
        self.assertEqual(self.peer.calls[-1]["syncResult"], "textSaved")
        with patch.object(self.app, "request", side_effect=AssertionError("offline means no phone")):
            self.assertTrue(self.app.library()["recoveredInterruptedUpdate"])
        self.assertFalse(plan.exists())

    def test_sync_publishes_files_and_preserves_user_work_and_language(self):
        first = self.app.sync()
        self.assertEqual(first["libraryStatus"], "ready")
        self.assertEqual(first["library"]["snapshot"], first["snapshot"])
        self.app.library(language="zh-CN")
        manifest = self.manifest()
        stable = self.app.root / "library" / next(row["path"] for row in manifest["records"] if row["id"] == "stable")
        timestamp = stable.stat().st_mtime_ns
        notes = self.app.root / "library" / "notes" / "project.md"
        notes.write_text("User-authored project notes", encoding="utf-8")
        self.peer.publish([record("stable"), record("added")])
        result = self.app.sync()
        self.assertEqual(result["libraryStatus"], "ready")
        self.assertEqual(result["library"]["updatedRecords"], 1)
        self.assertEqual(result["library"]["deletedRecords"], 1)
        self.assertEqual(self.manifest()["language"], "zh-CN")
        self.assertEqual(stable.stat().st_mtime_ns, timestamp)
        self.assertEqual(notes.read_text(encoding="utf-8"), "User-authored project notes")
        self.assertTrue(list((self.app.root / "library" / "archive").rglob("*.md")))
        self.assertEqual(self.app.metadata()["lastSync"]["downloadedRecords"], 1)
        self.assertEqual(set(result["timings"]), {"prepareSeconds", "transferAndCommitSeconds", "librarySeconds"})

    def test_file_failure_keeps_verified_database_and_offline_recovery_needs_no_phone(self):
        with patch("managed_library.maintain_library", side_effect=OSError("synthetic disk failure")):
            result = self.app.sync()
        self.assertEqual(result["libraryStatus"], "failed")
        self.assertEqual(result["libraryError"], "OSError")
        self.assertEqual(self.app.read("stable")["record"]["id"], "stable")
        self.assertFalse(self.peer.leases)
        with patch.object(self.app, "request", side_effect=AssertionError("offline means no phone")):
            recovered = self.app.library()
        self.assertEqual(recovered["recordCount"], 2)
        self.assertEqual(recovered["snapshot"], result["snapshot"])

    def test_unchanged_sync_repairs_missing_file_without_body_downloads(self):
        self.app.sync()
        target = self.app.root / "library" / self.manifest()["records"][0]["path"]
        target.unlink()
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertTrue(target.exists())
        self.assertEqual(result["library"]["updatedRecords"], 1)
        self.assertEqual(result["downloadedRecords"], 0)
        self.assertNotIn("recordManifest", [call["op"] for call in self.peer.calls])

    def test_older_sqlite_cache_can_create_files_without_sync_or_models(self):
        saved = record("legacy")
        metadata = {"snapshot": "a" * 64, "recordCount": 1, "assetCount": 0,
                    "sourceDeviceID": "synthetic-legacy-phone", "access": "text-only-read-only"}
        with self.app.db:
            self.app.db.execute("INSERT INTO records VALUES(?,?,?,?,?)",
                                (saved["id"], saved["kind"], saved["text"], saved["start"], json.dumps(saved)))
            self.app.db.executemany("INSERT INTO metadata VALUES(?,?)", [(key, json.dumps(value)) for key, value in metadata.items()])
        with patch.object(self.app, "request", side_effect=AssertionError("offline means no phone")):
            result = self.app.library(language="zh-CN")
        self.assertEqual(result["recordCount"], 1)
        self.assertEqual(self.manifest()["records"][0]["id"], "legacy")


if __name__ == "__main__":
    unittest.main()
