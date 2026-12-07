"""Linux secret-service backend and entrypoint, using synthetic helpers only."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import link_secrets


class BackendSelectionTests(unittest.TestCase):
    def test_windows_selects_credential_manager(self):
        with mock.patch.object(link_secrets.sys, "platform", "win32"):
            self.assertEqual(link_secrets.backend(), "windows")

    def test_linux_selects_secret_service(self):
        with mock.patch.object(link_secrets.sys, "platform", "linux"):
            self.assertEqual(link_secrets.backend(), "secret-service")

    def test_macos_refuses_instead_of_inventing_storage(self):
        # macOS keeps using the native Keychain through the Swift link.
        with mock.patch.object(link_secrets.sys, "platform", "darwin"):
            with self.assertRaises(link_secrets.CredentialError):
                link_secrets.backend()

    def test_invalid_profile_is_rejected_before_any_helper_runs(self):
        for profile in ["", "../fixture", "x" * 65, None]:
            with self.assertRaises(link_secrets.CredentialError):
                link_secrets._target(profile)


class SecretServiceTests(unittest.TestCase):
    """The helper is replaced, so these run identically on every host."""

    def test_missing_helper_reports_an_actionable_error(self):
        with mock.patch.object(link_secrets.shutil, "which", return_value=None):
            with self.assertRaisesRegex(
                link_secrets.CredentialError, "secret_service_helper_missing"
            ):
                link_secrets.read_secret("default")

    def test_password_never_becomes_a_command_argument(self):
        calls = []

        def fake_run(arguments, data=None):
            calls.append((arguments, data))
            return subprocess.CompletedProcess(arguments, 0, stdout="")

        with mock.patch.object(link_secrets.shutil, "which", return_value="/usr/bin/secret-tool"), \
                mock.patch.object(link_secrets, "_run", side_effect=fake_run):
            link_secrets.save_secret("23456789ABCDEFGH", "default")

        self.assertEqual(len(calls), 1)
        arguments, data = calls[0]
        self.assertNotIn("23456789ABCDEFGH", " ".join(arguments))
        self.assertEqual(data, "23456789ABCDEFGH\n")
        self.assertIn("store", arguments)

    def test_lookup_reads_the_secret_from_stdout(self):
        with mock.patch.object(link_secrets.shutil, "which", return_value="/usr/bin/secret-tool"), \
                mock.patch.object(link_secrets, "_run",
                                  return_value=subprocess.CompletedProcess([], 0, stdout="23456789ABCDEFGH\n")):
            self.assertEqual(link_secrets.read_secret("default"), "23456789ABCDEFGH")

    def test_locked_or_missing_collection_reads_as_unpaired(self):
        with mock.patch.object(link_secrets.shutil, "which", return_value="/usr/bin/secret-tool"), \
                mock.patch.object(link_secrets, "_run",
                                  return_value=subprocess.CompletedProcess([], 1, stdout="")):
            with self.assertRaisesRegex(link_secrets.CredentialError, "pair_on_local_terminal_first"):
                link_secrets.read_secret("default")

    def test_empty_stored_value_reads_as_unpaired(self):
        with mock.patch.object(link_secrets.shutil, "which", return_value="/usr/bin/secret-tool"), \
                mock.patch.object(link_secrets, "_run",
                                  return_value=subprocess.CompletedProcess([], 0, stdout="\n")):
            with self.assertRaisesRegex(link_secrets.CredentialError, "pair_on_local_terminal_first"):
                link_secrets.read_secret("default")

    def test_failed_store_explains_the_desktop_session_requirement(self):
        with mock.patch.object(link_secrets.shutil, "which", return_value="/usr/bin/secret-tool"), \
                mock.patch.object(link_secrets, "_run",
                                  return_value=subprocess.CompletedProcess([], 1, stdout="")):
            with self.assertRaisesRegex(link_secrets.CredentialError, "local_desktop_session"):
                link_secrets.save_secret("23456789ABCDEFGH", "default")


class LinuxEntrypointTests(unittest.TestCase):
    def bootstrap(self, *arguments):
        return subprocess.run(
            ["/bin/sh", str(ROOT / "scripts/bootstrap_linux.sh"), *arguments],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def test_check_is_offline_and_reports_linux_capabilities(self):
        result = self.bootstrap("check")
        if sys.platform != "linux":
            payload = json.loads(result.stdout)
            self.assertFalse(payload["ok"])
            return
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"], result.stdout)
        self.assertEqual(payload["platform"], "linux")
        self.assertTrue(payload["tlsPSK"])
        self.assertFalse(payload["downloadsStarted"])
        # Optional models stay unavailable on Linux; the base client does not.
        self.assertFalse(payload["optionalLocalModels"])

    def test_entrypoint_never_offers_optional_models(self):
        source = (ROOT / "scripts" / "bootstrap_linux.sh").read_text(encoding="utf-8")
        self.assertNotIn("llama", source)
        self.assertNotIn("whisper", source)


if __name__ == "__main__":
    unittest.main()
