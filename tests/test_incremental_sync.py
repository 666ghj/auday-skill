"""Synthetic contract tests for manifest-based, snapshot-bound text updates."""

import base64
from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import managed_library
from auday import Auday


def record(identity, text=None, **values):
    return {
        "id": identity,
        "kind": "transcript",
        "text": text if text is not None else "Synthetic text " + identity,
        "start": "2026-10-28T09:00:00+08:00",
        "timeZone": "Asia/Shanghai",
        **values,
    }


class IncrementalPeer:
    """Keep immutable synthetic generations, including distinct wire JSON bytes."""

    def __init__(self, rows, incremental=True):
        self.incremental = incremental
        self.source = "synthetic-incremental-phone"
        self.generations = {}
        self.leases = {}
        self.calls = []
        self.body_ids = []
        self.chunk_offsets = []
        self.descriptor_only = set()
        self.mutate = None
        self.before_data = None
        self.publish(rows)

    def publish(self, rows, access="text-only-read-only"):
        rows = sorted(copy.deepcopy(rows), key=lambda row: row["id"])
        # Compact JSON with original property order intentionally differs from
        # the desktop's sorted, spaced serialization. Hash the exact wire bytes.
        bodies = {
            row["id"]: json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            for row in rows
        }
        identity = hashlib.sha256(
            access.encode() + b"\0" + b"\0".join(bodies.values())
        ).hexdigest()
        self.generations[identity] = {"rows": rows, "bodies": bodies, "access": access}
        self.snapshot = identity

    @staticmethod
    def descriptor(identity, body):
        return {"id": identity, "recordTransfer": {
            "encoding": "json-utf8", "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }}

    def reset_observations(self):
        self.calls.clear()
        self.body_ids.clear()
        self.chunk_offsets.clear()

    def __call__(self, request):
        self.calls.append(copy.deepcopy(request))
        operation = request["op"]
        snapshot = request.get("snapshot", self.snapshot)
        token = request.get("lease")
        if token is not None and operation == "status":
            snapshot = self.leases[token]
        if operation == "prepareSnapshot":
            snapshot = self.snapshot
            if request.get("useSnapshotLease"):
                token = str(uuid.uuid4())
                self.leases[token] = snapshot
        generation = self.generations[snapshot]
        reply = {
            "ok": True, "schemaVersion": 1, "snapshot": snapshot,
            "sourceDeviceID": self.source,
        }
        if operation in ("status", "prepareSnapshot"):
            capabilities = {
                "onDemandSnapshot": True, "chunkedRecords": True,
                "snapshotLeases": True,
            }
            if self.incremental:
                capabilities["incrementalRecords"] = True
            reply.update(
                access=generation["access"], snapshotState="ready",
                snapshotCurrent=snapshot == self.snapshot,
                snapshotCapturedAt="2026-10-28T01:00:00Z",
                recordCount=len(generation["rows"]), assetCount=0,
                capabilities=capabilities,
            )
            if token is not None:
                reply["lease"] = token
        elif operation == "acquireSnapshot":
            token = str(uuid.uuid4())
            self.leases[token] = snapshot
            reply["lease"] = token
        elif operation == "releaseSnapshot":
            if self.leases.pop(request["lease"], None) is None:
                raise AssertionError("unknown synthetic lease")
        else:
            if self.leases.get(token) != snapshot:
                raise AssertionError("data request lost its captured snapshot lease")
            if self.before_data is not None:
                self.before_data(request)
            if operation in ("recordManifest", "list"):
                start = request["offset"]
                page_size = (2000 if request.get("bulk") else 1000) if operation == "recordManifest" else 100
                page = generation["rows"][start:start + page_size]
                if operation == "recordManifest":
                    if not self.incremental:
                        raise AssertionError("incremental operation sent to legacy companion")
                    values = [self.descriptor(row["id"], generation["bodies"][row["id"]]) for row in page]
                else:
                    values = copy.deepcopy(page)
                    self.body_ids.extend(row["id"] for row in page)
                reply.update(records=values, nextOffset=(
                    start + len(page) if start + len(page) < len(generation["rows"]) else None
                ))
            elif operation == "readRecords":
                identities = request["ids"]
                if not self.incremental:
                    raise AssertionError("incremental operation sent to legacy companion")
                if not 1 <= len(identities) <= (400 if request.get("bulk") else 100) or len(set(identities)) != len(identities):
                    raise AssertionError("invalid synthetic batch request")
                values = []
                for identity in identities:
                    body = generation["bodies"][identity]
                    value = self.descriptor(identity, body)
                    if identity not in self.descriptor_only and len(body) < 65536:
                        value["data"] = base64.b64encode(body).decode("ascii")
                    values.append(value)
                self.body_ids.extend(identities)
                reply["records"] = values
            elif operation == "recordChunk":
                identity = request["id"]
                body = generation["bodies"][identity]
                offset, length = request["offset"], request["length"]
                chunk = body[offset:offset + length]
                self.chunk_offsets.append((identity, offset))
                reply.update(
                    id=identity, offset=offset, size=len(body),
                    sha256=hashlib.sha256(body).hexdigest(),
                    chunkSHA256=hashlib.sha256(chunk).hexdigest(),
                    data=base64.b64encode(chunk).decode("ascii"),
                )
            elif operation == "assets":
                reply.update(assets=[], nextOffset=None)
            else:
                raise AssertionError(operation)
        if self.mutate is not None:
            self.mutate(request, reply)
        return reply


class FrameBudgetPeer(IncrementalPeer):
    """Apply the phone's 1 MiB batch budget, omitting bodies that do not fit."""

    def __init__(self, rows):
        super().__init__(rows)
        self.max_batch_bytes = 0

    def __call__(self, request):
        reply = super().__call__(request)
        if request["op"] == "readRecords":
            pending = [(row, row.pop("data", None)) for row in reply["records"]]
            for row, data in pending:
                if data is None:
                    continue
                row["data"] = data
                if len(json.dumps(reply, separators=(",", ":")).encode()) > 1024 * 1024:
                    row.pop("data")
            size = len(json.dumps(reply, separators=(",", ":")).encode())
            self.max_batch_bytes = max(self.max_batch_bytes, size)
        return reply


class IncrementalSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="auday-incremental-synthetic-")
        self.rows = [record("stable"), record("edited"), record("removed")]
        self.peer = IncrementalPeer(self.rows)
        self.app = Auday(self.temp.name, transport=self.peer)
        self.progress = patch.dict(os.environ, {"AUDAY_PROGRESS": "0"})
        self.progress.start()

    def tearDown(self):
        self.progress.stop()
        self.app.close()
        self.temp.cleanup()

    def committed_state(self):
        return (
            list(self.app.db.execute("SELECT * FROM records ORDER BY id")),
            list(self.app.db.execute("SELECT * FROM assets ORDER BY id")),
            self.app.metadata(),
        )

    def prepare_update(self):
        self.app.sync()
        previous = self.committed_state()
        self.peer.publish([record("stable"), record("edited", "Updated 合成正文"), record("added")])
        self.peer.reset_observations()
        return previous

    def test_body_progress_counts_only_changed_records_in_verified_batches(self):
        self.app.sync()
        self.peer.reset_observations()
        self.peer.mutate = lambda _, reply: reply.get("capabilities", {}).update(syncProgressV1=True)
        self.peer.publish(self.rows + [record(f"new-{n:03d}") for n in range(205)])
        self.peer.descriptor_only.add("new-003")
        self.assertEqual(self.app.sync()["reusedRecords"], 3)
        self.assertEqual([call.get("syncProgress") for call in self.peer.calls if call["op"] == "readRecords"],
                         [{"completed": count, "total": 205} for count in (0, 100, 200)])
        self.assertFalse(any("syncProgress" in call for call in self.peer.calls
                             if call["op"] not in ("readRecords", "status")))
        self.assertTrue(self.peer.chunk_offsets)

    def test_body_progress_requires_boolean_opt_in(self):
        for value in (False, None, 1, "true"):
            with self.subTest(value=value):
                self.peer.reset_observations()
                self.peer.mutate = lambda _, reply: reply.get("capabilities", {}).update(syncProgressV1=value)
                self.app.sync(mode="full")
                self.assertTrue(self.peer.body_ids)
                self.assertFalse(any("syncProgress" in call for call in self.peer.calls))

    def test_token_alone_cannot_enable_progress_without_negotiated_leases(self):
        def change_capabilities(request, reply):
            if request["op"] == "prepareSnapshot":
                reply["capabilities"].update(syncProgressV1=True, snapshotLeases=1)

        self.peer.mutate = change_capabilities
        self.app.sync()
        self.assertTrue(self.peer.body_ids)
        self.assertFalse(any("syncProgress" in call for call in self.peer.calls))
        self.assertFalse(self.peer.leases)

    def test_invalid_body_stops_before_next_batch_and_reports_failure(self):
        def damage(request, reply):
            reply.get("capabilities", {}).update(syncProgressV1=True, syncFeedback=True)
            if request["op"] == "readRecords":
                reply["records"][-1]["data"] = ""

        self.peer.publish([record(str(i)) for i in range(101)])
        self.peer.mutate = damage
        with self.assertRaisesRegex(ValueError, "record_hash_mismatch"):
            self.app.sync()
        self.assertEqual([call["syncProgress"] for call in self.peer.calls if "syncProgress" in call],
                         [{"completed": 0, "total": 101}])
        self.assertEqual(self.peer.calls[-1]["syncResult"], "textFailed")
        self.assertFalse(self.peer.leases)

    def test_initial_sync_and_only_new_or_changed_bodies_on_next_update(self):
        first = self.app.sync()
        self.assertEqual(first["requestedMode"], "incremental")
        self.assertEqual(first["effectiveMode"], "incremental")
        self.assertEqual(first["downloadedRecords"], 3)
        self.assertEqual(first["reusedRecords"], 0)
        self.assertEqual(set(self.peer.body_ids), {"stable", "edited", "removed"})
        self.peer.publish([record("stable"), record("edited", "Updated 合成正文"), record("added")])
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(result["downloadedRecords"], 2)
        self.assertEqual(result["reusedRecords"], 1)
        self.assertEqual(result["changedRecords"], 2)
        self.assertEqual(result["deletedRecords"], 1)
        self.assertEqual(set(self.peer.body_ids), {"edited", "added"})
        self.assertEqual(self.app.read("edited")["record"]["text"], "Updated 合成正文")
        with self.assertRaisesRegex(ValueError, "record_not_found"):
            self.app.read("removed")
        self.assertFalse(self.peer.leases)

    @unittest.skipUnless(sys.platform == "win32", "Windows extended-length paths")
    def test_windows_sync_publishes_and_recovers_markdown_with_long_archive_paths(self):
        parent = Path(tempfile.mkdtemp(prefix="auday-long-path-synthetic-")).resolve()
        extended_parent = Path("\\\\?\\" + str(parent))
        self.addCleanup(shutil.rmtree, extended_parent)
        data_root = parent / ("x" * max(1, 140 - len(str(parent))))
        extended_root = extended_parent / data_root.name / "default" / "library"
        initial = [record("changed"), record("removed"), record("edited")]
        peer = IncrementalPeer(initial)
        with closing(Auday(data_root, transport=peer)) as app:
            self.assertEqual(app.sync()["libraryStatus"], "ready")
            library = app.root / "library"
            manifest_path = extended_root / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            paths = {entry["id"]: entry["path"] for entry in manifest["records"]}
            before = (extended_root / paths["changed"]).read_bytes()
            removed = (extended_root / paths["removed"]).read_bytes()
            (extended_root / paths["edited"]).write_bytes(b"Local edit to keep")
            note = extended_root / "notes" / "note.md"
            note.write_bytes(b"Independent note")

            peer.publish([record("changed", "Updated source"), record("edited"), record("new")])
            updated = app.sync()
            self.assertEqual(updated["effectiveMode"], "incremental")
            self.assertEqual(updated["libraryStatus"], "ready", updated.get("libraryError"))
            self.assertFalse((extended_root / paths["removed"]).exists())
            archived = list((extended_root / "archive").rglob("*.md"))
            self.assertTrue(any(len(str(library / path.relative_to(extended_root))) >= 260 for path in archived))
            archive_contents = [path.read_bytes() for path in archived]
            self.assertIn(before, archive_contents)
            self.assertIn(removed, archive_contents)
            self.assertIn(b"Local edit to keep", [path.read_bytes() for path in
                                                (extended_root / "conflicts").rglob("*.md")])

            peer.publish([record("changed", "Recovered source"), record("new")])
            with patch.object(managed_library, "_preserve",
                              side_effect=OSError("synthetic publication interruption")):
                self.assertEqual(app.sync()["libraryStatus"], "failed")
            self.assertEqual(json.loads(manifest_path.read_text(encoding="utf-8"))["snapshot"],
                             updated["snapshot"])
            self.assertTrue((extended_root / ".pending" / "plan.json").is_file())
            request_count = len(peer.calls)
            self.assertTrue(app.library()["recoveredInterruptedUpdate"])
            self.assertEqual(len(peer.calls), request_count)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["snapshot"], peer.snapshot)
            self.assertFalse((extended_root / ".pending").exists())
            self.assertEqual(note.read_bytes(), b"Independent note")
            self.assertIn(b"Recovered source", (extended_root / paths["changed"]).read_bytes())
            for relative, digest in manifest["files"].items():
                self.assertEqual(hashlib.sha256((extended_root / relative).read_bytes()).hexdigest(), digest)

    def test_wire_hashes_survive_reopen_without_rehashing_reserialized_json(self):
        self.app.sync()
        local = self.app.db.execute("SELECT body FROM records WHERE id='stable'").fetchone()[0].encode()
        remote = self.peer.generations[self.peer.snapshot]["bodies"]["stable"]
        self.assertNotEqual(hashlib.sha256(local).digest(), hashlib.sha256(remote).digest())
        self.app.close()
        self.app = Auday(self.temp.name, transport=self.peer)
        self.peer.publish([*self.rows, record("new")])
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(self.peer.body_ids, ["new"])
        self.assertEqual(result["reusedRecords"], 3)

    def test_unchanged_snapshot_transfers_no_bodies(self):
        self.app.sync()
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(result["downloadedRecords"], 0)
        self.assertEqual(result["reusedRecords"], 3)
        self.assertEqual(result["changedRecords"], 0)
        self.assertEqual(result["deletedRecords"], 0)
        self.assertEqual(self.peer.body_ids, [])
        self.assertNotIn("recordManifest", [call["op"] for call in self.peer.calls])
        self.assertFalse(self.peer.leases)

    def test_explicit_full_retransfers_every_body_even_for_unchanged_snapshot(self):
        self.app.sync()
        self.peer.reset_observations()
        result = self.app.sync(mode="full")
        self.assertEqual(result["requestedMode"], "full")
        self.assertEqual(result["effectiveMode"], "full")
        self.assertEqual(result["downloadedRecords"], 3)
        self.assertEqual(result["reusedRecords"], 0)
        self.assertEqual(result["changedRecords"], 0)
        self.assertEqual(sorted(self.peer.body_ids), ["edited", "removed", "stable"])

    def test_full_sync_repairs_query_columns_even_when_record_body_is_intact(self):
        self.app.sync()
        with self.app.db:
            self.app.db.execute(
                "UPDATE records SET text='damaged projection',kind='memory',date='' WHERE id='stable'"
            )
        self.app.sync(mode="full")
        matches = self.app.search("Synthetic text stable", kind="transcript", date="2026-10-28")
        self.assertEqual([row["id"] for row in matches["records"]], ["stable"])

    def test_legacy_companion_falls_back_explicitly_without_new_operations(self):
        self.peer.incremental = False
        result = self.app.sync()
        self.assertEqual(result["requestedMode"], "incremental")
        self.assertEqual(result["effectiveMode"], "full")
        self.assertTrue(result["fallbackReason"])
        self.assertEqual(result["downloadedRecords"], 3)
        self.assertNotIn("recordManifest", [call["op"] for call in self.peer.calls])
        self.assertNotIn("readRecords", [call["op"] for call in self.peer.calls])

    def test_legacy_full_mode_also_ignores_snapshot_shortcut(self):
        self.peer.incremental = False
        self.app.sync()
        self.peer.reset_observations()
        result = self.app.sync(mode="full")
        self.assertEqual(result["downloadedRecords"], 3)
        self.assertEqual(len(self.peer.body_ids), 3)

    def test_local_body_corruption_is_repaired_with_same_snapshot(self):
        self.app.sync()
        damaged = record("stable", "Locally corrupted synthetic content")
        with self.app.db:
            self.app.db.execute("UPDATE records SET body=? WHERE id='stable'", (json.dumps(damaged),))
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(self.peer.body_ids, ["stable"])
        self.assertEqual(result["downloadedRecords"], 1)
        self.assertEqual(self.app.read("stable")["record"], record("stable"))

    def test_missing_local_record_is_repaired_with_same_snapshot(self):
        self.app.sync()
        with self.app.db:
            self.app.db.execute("DELETE FROM records WHERE id='stable'")
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(self.peer.body_ids, ["stable"])
        self.assertEqual(result["recordCount"], 3)
        self.assertEqual(self.app.read("stable")["record"], record("stable"))

    def test_empty_remote_snapshot_removes_only_the_query_projection(self):
        self.app.sync()
        audio = self.app.root / "audio" / "synthetic-downloaded.bin"
        audio.parent.mkdir()
        audio.write_bytes(b"independent verified synthetic audio")
        self.peer.publish([])
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(result["recordCount"], 0)
        self.assertEqual(result["downloadedRecords"], 0)
        self.assertEqual(result["deletedRecords"], 3)
        self.assertEqual(self.app.db.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
        self.assertEqual(audio.read_bytes(), b"independent verified synthetic audio")

    def test_bulk_transfer_is_explicit_and_counts_only_changed_records(self):
        self.peer.publish([record(f"id/{n:04d}", "真实的合成文本 /") for n in range(2007)])
        self.peer.mutate = lambda _, r: r.get("capabilities", {}).update(bulkPagesV1=True, syncProgressV1=True)
        result = self.app.sync()
        pages = [r for r in self.peer.calls if r["op"] == "recordManifest"]
        reads = [r for r in self.peer.calls if r["op"] == "readRecords"]
        self.assertEqual([r["offset"] for r in pages], [0, 2000])
        self.assertTrue(all(r.get("bulk") is True and r.get("lease") for r in pages + reads))
        self.assertEqual([len(r["ids"]) for r in reads], [400] * 5 + [7])
        self.assertEqual([r["syncProgress"]["completed"] for r in reads], list(range(0, 2007, 400)))
        self.assertEqual(result["downloadedRecords"], 2007)
        self.peer.reset_observations()
        self.assertEqual(self.app.sync()["downloadedRecords"], 0)
        self.assertFalse(any("bulk" in r for r in self.peer.calls))

    def test_bulk_advertisement_must_be_a_boolean(self):
        self.peer.publish([record(str(n)) for n in range(203)])
        self.peer.mutate = lambda _, r: r.get("capabilities", {}).update(bulkPagesV1=1)
        self.app.sync()
        self.assertFalse(any("bulk" in r for r in self.peer.calls))
        self.assertEqual([len(r["ids"]) for r in self.peer.calls if r["op"] == "readRecords"], [100, 100, 3])

    def test_pagination_and_batches_cover_complete_manifest(self):
        rows = [record(f"synthetic-{number:04d}") for number in range(2007)]
        self.peer.publish(rows)
        result = self.app.sync()
        self.assertEqual(result["downloadedRecords"], len(rows))
        pages = [call["offset"] for call in self.peer.calls if call["op"] == "recordManifest"]
        self.assertEqual(pages, [0, 1000, 2000])
        batches = [call["ids"] for call in self.peer.calls if call["op"] == "readRecords"]
        self.assertTrue(batches)
        self.assertTrue(all(1 <= len(batch) <= 100 for batch in batches))
        self.assertEqual(sorted(identity for batch in batches for identity in batch), sorted(row["id"] for row in rows))
        self.assertEqual(len(self.peer.body_ids), len(set(self.peer.body_ids)))

    def test_byte_budget_batches_avoid_chunk_requests_for_ordinary_records(self):
        rows = [record(f"synthetic-{number:03d}", "x" * 20000) for number in range(100)]
        self.peer = FrameBudgetPeer(rows)
        self.app.transport = self.peer
        result = self.app.sync()
        batches = [call for call in self.peer.calls if call["op"] == "readRecords"]
        self.assertEqual(result["downloadedRecords"], 100)
        # These bodies need several bounded batches, not one oversized batch
        # followed by dozens of individual recordChunk connections.
        self.assertGreater(len(batches), 1)
        self.assertLessEqual(len(batches), 4)
        self.assertEqual(self.peer.chunk_offsets, [])
        self.assertLessEqual(self.peer.max_batch_bytes, 1024 * 1024)
        self.assertEqual(self.app.read(rows[-1]["id"])["record"], rows[-1])

    def test_descriptor_only_batch_entries_use_verified_record_chunks(self):
        large = record("large", "合成 Unicode " * 90000)
        self.peer.publish([record("small"), large])
        self.peer.descriptor_only.add("small")
        result = self.app.sync()
        self.assertEqual(result["downloadedRecords"], 2)
        self.assertEqual(self.app.read("large")["record"], large)
        self.assertEqual({identity for identity, _ in self.peer.chunk_offsets}, {"large", "small"})
        self.assertGreater(len(self.peer.chunk_offsets), 2)

    def test_new_phone_arrivals_do_not_change_captured_manifest(self):
        old_snapshot = self.peer.snapshot
        switched = False

        def publish_during_transfer(request):
            nonlocal switched
            if request["op"] == "recordManifest" and not switched:
                switched = True
                self.peer.publish([*self.rows, record("later")])

        self.peer.before_data = publish_during_transfer
        result = self.app.sync()
        self.assertEqual(result["snapshot"], old_snapshot)
        self.assertEqual(result["recordCount"], 3)
        self.assertFalse(result["sourceSnapshotCurrent"])
        self.assertEqual(sum(call["op"] == "prepareSnapshot" for call in self.peer.calls), 1)
        with self.assertRaisesRegex(ValueError, "record_not_found"):
            self.app.read("later")
        self.assertFalse(self.peer.leases)

    def test_reduced_scope_commits_phone_projection_without_audio_references(self):
        rows = [record("stable", audioAssetIDs=["synthetic-audio"])]
        self.peer.publish(rows, access="text-and-audio-read-only")
        self.app.sync()
        self.peer.publish([record("stable")], access="text-only-read-only")
        self.peer.reset_observations()
        result = self.app.sync()
        self.assertEqual(result["access"], "text-only-read-only")
        self.assertEqual(result["downloadedRecords"], 1)
        self.assertNotIn("audioAssetIDs", self.app.read("stable")["record"])

    def test_text_only_body_cannot_smuggle_audio_references(self):
        previous = self.prepare_update()
        self.peer.publish([record("bad", audioAssetIDs=["synthetic-audio"])])
        with self.assertRaises(ValueError):
            self.app.sync()
        self.assertEqual(self.committed_state(), previous)
        self.assertFalse(self.peer.leases)

    def test_changed_device_is_rejected_without_replacing_library(self):
        previous = self.prepare_update()
        self.peer.source = "another-synthetic-phone"
        with self.assertRaisesRegex(ValueError, "source_device_changed"):
            self.app.sync()
        self.assertEqual(self.committed_state(), previous)

    def test_corrupt_inline_bytes_do_not_commit_partial_update_or_deletions(self):
        previous = self.prepare_update()

        def corrupt(request, reply):
            if request["op"] == "readRecords":
                reply["records"][0]["data"] = base64.b64encode(b"{}").decode("ascii")

        self.peer.mutate = corrupt
        with self.assertRaises(ValueError):
            self.app.sync()
        self.assertEqual(self.committed_state(), previous)
        self.assertFalse(self.peer.leases)

    def test_invalid_manifest_entries_do_not_commit_or_fall_back_silently(self):
        previous = self.prepare_update()
        invalid = [
            lambda rows: rows.append(copy.deepcopy(rows[0])),
            lambda rows: rows.pop(),
            lambda rows: rows[0]["recordTransfer"].update(size=True),
            lambda rows: rows[0]["recordTransfer"].update(size=0),
            lambda rows: rows[0]["recordTransfer"].update(size=128 * 1024 * 1024 + 1),
            lambda rows: rows[0]["recordTransfer"].update(sha256="not-a-sha256"),
            lambda rows: rows[0]["recordTransfer"].update(encoding="other"),
        ]
        for change in invalid:
            with self.subTest(change=change):
                self.peer.reset_observations()

                def corrupt(request, reply):
                    if request["op"] == "recordManifest":
                        change(reply["records"])

                self.peer.mutate = corrupt
                with self.assertRaises(ValueError):
                    self.app.sync()
                self.assertEqual(self.committed_state(), previous)
                self.assertFalse(self.peer.leases)
                self.assertNotIn("list", [call["op"] for call in self.peer.calls])

    def test_manifest_cannot_switch_snapshot_mid_page(self):
        previous = self.prepare_update()

        def corrupt(request, reply):
            if request["op"] == "recordManifest":
                reply["snapshot"] = "0" * 64

        self.peer.mutate = corrupt
        with self.assertRaises(ValueError):
            self.app.sync()
        self.assertEqual(self.committed_state(), previous)
        self.assertFalse(self.peer.leases)

    def test_incomplete_or_unrequested_batch_is_rejected_atomically(self):
        previous = self.prepare_update()
        alterations = [
            lambda values: values.pop(),
            lambda values: values.append(copy.deepcopy(values[0])),
            lambda values: values[0].update(id="unrequested-synthetic-id"),
            lambda values: values[0]["recordTransfer"].update(sha256="0" * 64),
        ]
        for change in alterations:
            with self.subTest(change=change):
                def corrupt(request, reply):
                    if request["op"] == "readRecords":
                        change(reply["records"])

                self.peer.mutate = corrupt
                with self.assertRaises(ValueError):
                    self.app.sync()
                self.assertEqual(self.committed_state(), previous)
                self.assertFalse(self.peer.leases)

    def test_interrupted_download_does_not_commit_manifest_deletions(self):
        previous = self.prepare_update()

        def interrupt(request, reply):
            if request["op"] == "readRecords":
                raise ConnectionError("synthetic interruption")

        self.peer.mutate = interrupt
        with self.assertRaises(ConnectionError):
            self.app.sync()
        self.assertEqual(self.committed_state(), previous)
        self.assertFalse(self.peer.leases)

    def test_unknown_mode_is_rejected_before_contacting_phone(self):
        with self.assertRaises(ValueError):
            self.app.sync(mode="unexpected")
        self.assertEqual(self.peer.calls, [])


if __name__ == "__main__":
    unittest.main()
