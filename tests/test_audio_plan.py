"""Preflight is read-only and cannot fetch any audio or change the verified cache."""

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from auday import Auday
from audio_plan import audio_paths, plan_audio, record_audio_rate, resumable_offset


def digest(data):
    return hashlib.sha256(data).hexdigest()


def descriptor(identity, **changes):
    return {"id": identity, "preparation": "on-demand", "contentRevision": digest(identity.encode()),
            "duration": 900, **changes}


class AudioPlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Auday(temp.name, transport=lambda _: self.fail("No phone I/O during preflight"))
        self.addCleanup(self.app.close)
        self.phone = "synthetic-preflight-device"
        override = patch.dict(os.environ, {"AUDAY_AUDIO_BYTES_PER_SECOND": ""})
        override.start()
        self.addCleanup(override.stop)

    def plan(self, assets, streaming=False, phone=None):
        return plan_audio(self.app, assets, streaming=streaming, source_device_id=phone or self.phone)

    def prepare(self, asset, content):
        saved = dict(asset, size=len(content), sha256=digest(content), mime="audio/mp4")
        with self.app.db:
            self.app.db.execute("INSERT OR REPLACE INTO metadata VALUES('sourceDeviceID',?)",
                                (json.dumps(self.phone),))
            self.app.db.execute("INSERT OR REPLACE INTO assets VALUES(?,?)", (saved["id"], json.dumps(saved)))
        final, partial = audio_paths(self.app.root, saved)
        final.parent.mkdir(exist_ok=True)
        return final, partial

    def test_all_is_default_and_on_demand_skips_only_audio(self):
        before = self.app.metadata()
        result = self.plan([descriptor("a", estimatedBytes=3_670_000), descriptor("b")])
        self.assertEqual(result["default"], "all")
        self.assertEqual([row["choice"] for row in result["choices"]], ["all", "on-demand"])
        self.assertEqual(result["choices"][1]["estimatedBytes"], 0)
        self.assertEqual(result["choices"][1]["estimatedSeconds"], {"min": 0, "max": 0})
        self.assertEqual(result["sizeBasis"], {"exact": 0, "phoneEstimate": 1, "duration": 1, "unknown": 0})
        self.assertEqual(result["estimatedBytesRange"], {"min": 7_270_000, "max": 10_870_000})
        self.assertEqual(result["pending"], 2)
        self.assertGreaterEqual(result["estimatedSeconds"]["min"], 1)
        self.assertGreater(result["estimatedSeconds"]["max"], result["estimatedSeconds"]["min"])
        self.assertEqual(self.app.metadata(), before)
        self.assertFalse((self.app.root / "audio").exists())
        self.assertNotIn(self.phone, json.dumps(result))

    def test_short_recordings_have_per_asset_cost_and_clear_time_units(self):
        one = [descriptor("single", estimatedBytes=1_000_000)]
        tiny = [descriptor(str(i), estimatedBytes=1000) for i in range(1000)]
        for streaming in (True, False):
            many = self.plan(tiny, streaming=streaming)
            single = self.plan(one, streaming=streaming)
            self.assertEqual(many["estimatedBytes"], single["estimatedBytes"])
            self.assertGreater(many["estimatedSeconds"]["max"], single["estimatedSeconds"]["max"])
            self.assertIn("MB", many["message"])
        bulk = self.plan([descriptor("large", estimatedBytes=3_000_000_000)], streaming=True)
        self.assertIn("GB", bulk["message"])
        self.assertIn("min", bulk["message"])
        self.assertIn("assumed", bulk["message"])
        self.assertGreater(self.plan(one, streaming=True)["bytesPerSecond"], self.plan(one)["bytesPerSecond"])

    def test_zero_and_unknown_differ(self):
        empty = self.plan([])
        self.assertEqual(empty["estimatedSeconds"], {"min": 0, "max": 0})
        self.assertEqual(empty["estimatedBytes"], 0)
        for invalid in [None, -1, True, "100", 0, float("nan"), float("inf"), 10**400]:
            with self.subTest(value=str(invalid)[:20]):
                result = self.plan([descriptor("a", duration=invalid, estimatedBytes=invalid),
                                    {"id": "b", "size": 99, "sha256": "0" * 64}])
                self.assertIsNone(result["estimatedSeconds"])
                self.assertIsNone(result["estimatedBytes"])
                self.assertEqual(result["knownBytes"], 99)
                self.assertEqual(result["unknownAssets"], 1)
                self.assertIsNone(result["diskSpaceSufficient"])
                json.dumps(result, allow_nan=False)

    def test_validated_cached_content_requires_matching_revision_and_source(self):
        asset = descriptor("a")
        final, _ = self.prepare(asset, b"source")
        final.write_bytes(b"source")
        result = self.plan([asset])
        self.assertEqual((result["total"], result["cached"], result["pending"]), (1, 1, 0))
        self.assertEqual(result["cachedBytes"], 6)
        self.assertEqual(result["estimatedBytes"], 0)
        self.assertEqual(self.plan([asset], phone="different")["cached"], 0)
        changed = dict(asset, contentRevision="0"*64)
        self.assertEqual(self.plan([changed])["cached"], 0)
        final.write_bytes(b"edited")
        damaged = self.plan([asset])
        self.assertEqual((damaged["cached"], damaged["estimatedBytes"]), (0, 6))
        self.assertEqual(final.read_bytes(), b"edited")

    def test_partial_requires_matching_digest_and_valid_size(self):
        asset = descriptor("abc")
        final, partial = self.prepare(asset, b"synthetic")
        partial.write_bytes(b"syn")
        plan = self.plan([asset])
        self.assertEqual((plan["pending"], plan["resumableBytes"], plan["estimatedBytes"]), (1, 3, 6))
        self.assertFalse(final.exists())
        changed = dict(asset, contentRevision="0"*64)
        self.assertEqual(self.plan([changed])["resumableBytes"], 0)
        other = dict(asset, sha256="1"*64, size=9, mime="audio/mp4")
        self.assertEqual(self.plan([other])["resumableBytes"], 0)
        prepared = dict(asset, size=9, sha256=digest(b"synthetic"), mime="audio/mp4")
        partial.write_bytes(b"synthetic")
        self.assertEqual(resumable_offset(self.app.root, prepared), 9)
        self.assertEqual(self.plan([asset])["estimatedBytes"], 0)
        partial.write_bytes(b"corrupted")
        self.assertEqual(resumable_offset(self.app.root, prepared), 0)
        self.assertEqual(self.plan([asset])["resumableBytes"], 0)
        partial.write_bytes(b"oversized backup")
        self.assertEqual(self.plan([asset])["resumableBytes"], 0)
        self.assertEqual(partial.read_bytes(), b"oversized backup")

    def test_cache_names_match_legacy_and_on_demand_paths(self):
        value = b"identical"
        common = {"size": len(value), "sha256": digest(value), "mime": "audio/mp4"}
        name = self.app.root / "audio" / digest(value)
        final, partial = audio_paths(self.app.root, dict(id="legacy", **common))
        self.assertEqual(final, name.with_suffix(".m4a"))
        self.assertEqual(partial, name.with_suffix(".partial"))
        final.parent.mkdir()
        final.write_bytes(value)
        self.assertEqual(self.plan([dict(id="legacy", **common)])["cached"], 1)
        a = descriptor("a", **common)
        b = descriptor("b", **common)
        afile, apartial = audio_paths(self.app.root, a)
        self.assertEqual(afile.name, digest(value) + "-" + digest(b"a") + ".m4a")
        self.assertEqual(apartial.name, digest(value) + "-" + digest(b"a") + ".partial")
        afile.write_bytes(value)
        plan = self.plan([a, b])
        self.assertEqual((plan["cached"], plan["pending"]), (1, 1))
        for bad in [None, "../source", "g"*64, 4, ["invalid"]]:
            self.assertEqual(audio_paths(self.app.root, dict(a, sha256=bad)), (None, None))

    def test_low_disk_and_failed_free_space_query(self):
        asset = {"id": "large", "size": 3000, "sha256": "1"*64}
        with patch("audio_plan.shutil.disk_usage") as usage:
            usage.return_value.free = 1024
            result = self.plan([asset])
            self.assertFalse(result["diskSpaceSufficient"])
            self.assertIn("space", result["message"].lower())
            self.assertFalse(self.plan([asset, descriptor("unknown", duration=None)])["diskSpaceSufficient"])
            usage.side_effect = OSError("synthetic")
            self.assertIsNone(self.plan([asset])["diskSpaceSufficient"])

    def test_speed_is_local_persistent_and_specific_to_protocol_and_phone(self):
        asset = descriptor("a", estimatedBytes=100_000_000)
        legacy = self.plan([asset])
        with patch.dict(os.environ, {"AUDAY_AUDIO_BYTES_PER_SECOND": "1000000"}):
            self.assertEqual(self.plan([asset])["bytesPerSecond"], 1_000_000)
        record_audio_rate(self.app, source_device_id=self.phone, streaming=False,
                          downloaded_bytes=20_000_000, seconds=10)
        reopened = Auday(self.app.root.parent)
        self.addCleanup(reopened.close)
        observed = plan_audio(reopened, [asset], streaming=False, source_device_id=self.phone)
        self.assertEqual((observed["bytesPerSecond"], observed["rateSource"]), (2_000_000, "measured"))
        self.assertEqual(self.app.metadata(), {})
        self.assertGreater(observed["estimatedSeconds"]["max"], legacy["estimatedSeconds"]["max"])
        self.assertEqual(self.plan([asset], phone="other")["bytesPerSecond"], legacy["bytesPerSecond"])
        self.assertNotEqual(self.plan([asset], streaming=True)["rateSource"], "measured")
        for bad in [0, -1, False, None, float("inf"), float("nan")]:
            record_audio_rate(self.app, source_device_id=self.phone, streaming=False,
                              downloaded_bytes=1_000_000, seconds=bad)
        record_audio_rate(self.app, source_device_id=self.phone, streaming=False, downloaded_bytes=0, seconds=1)
        self.assertEqual(self.plan([asset])["bytesPerSecond"], 2_000_000)

    def test_invalid_override_falls_back_and_recording_preserves_open_transactions(self):
        for override in ("-1", "0", "unknown", "Infinity"):
            with patch.dict(os.environ, {"AUDAY_AUDIO_BYTES_PER_SECOND": override}):
                self.assertEqual(self.plan([])["rateSource"], "default")
        self.app.db.execute("INSERT INTO metadata VALUES('test', 'true')")
        record_audio_rate(self.app, source_device_id=self.phone, streaming=False,
                          downloaded_bytes=4_000_000, seconds=1)
        self.assertTrue(self.app.db.in_transaction)
        self.app.db.rollback()
        self.assertEqual(self.app.metadata(), {})

    def test_read_only_db_does_not_turn_success_into_a_failure(self):
        self.app.db.execute("PRAGMA query_only=ON")
        record_audio_rate(self.app, source_device_id=self.phone, streaming=True, downloaded_bytes=4_000_000, seconds=1)
        self.assertEqual(self.plan([descriptor("a")], streaming=True)["rateSource"], "default")


if __name__ == "__main__":
    unittest.main()
