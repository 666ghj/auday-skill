"""Windows connection security/interop tests, using synthetic secrets and peers."""

import contextlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_link as link
import windows_credentials as credentials
from python_peer import PythonPeer

HAS_PSK = getattr(ssl, "HAS_PSK", False) and hasattr(ssl.SSLContext, "set_psk_client_callback")


def generated_password():
    return "".join(secrets.choice(link.ALPHABET) for _ in range(16))


def stream_command(value, command=None):
    helper = command or [sys.executable, str(ROOT / "scripts/windows_link.py")]
    return subprocess.run(
        [*helper, "stream"],
        input=json.dumps(value).encode() + b"\n", capture_output=True, timeout=15,
    )


def stream_request(peer):
    return {"host": "127.0.0.1", "port": peer.port, "password": peer.password,
            "request": {"op": "audioStream", "snapshot": "a" * 64, "lease": str(uuid.uuid4()),
                        "items": [{"id": "synthetic", "offset": 0}]}}


class WindowsLinkBoundaries(unittest.TestCase):
    def test_stream_rejects_non_audio_request_before_credential_lookup(self):
        for request in (None, [], {"op": "status"}, {"op": "audio"}):
            with self.subTest(request=request):
                result = stream_command({"request": request})
                self.assertEqual(result.returncode, 1)
                size, = struct.unpack(">I", result.stdout[:4])
                self.assertEqual(size, len(result.stdout) - 4)
                self.assertEqual(json.loads(result.stdout[4:]), {"ok": False, "error": "invalid_request"})

    def test_stream_does_not_append_an_error_after_partial_output(self):
        password = generated_password()

        class ShortPipe(io.BytesIO):
            def write(self, block):
                return super().write(block[:2])

        def interrupted(*args, stream_write, **kwargs):
            stream_write(b"\x00\xff\r\n")
            raise RuntimeError(password)

        value = {"profile": "synthetic", "request": {"op": "audioStream"}}
        with mock.patch.object(link, "read_secret", return_value=password) as read, \
                mock.patch.object(link, "request", side_effect=interrupted), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(value))):
            output = ShortPipe()
            self.assertEqual(link.stream(output), 1)
            self.assertEqual(output.getvalue(), b"\x00\xff\r\n")
            read.assert_called_once_with("synthetic")

    def test_password_normalization_and_weak_rejection(self):
        self.assertEqual(link.communication_key("23456789ABCDEFGH"),
                         link.communication_key("2345-6789 abcd-efgh"))
        self.assertEqual(len(link.communication_key("23456789ABCDEFGH")), 32)
        for password in [None, "password123", "A" * 16, "23456789ABCDEFGI"]:
            with self.assertRaises(link.LinkError):
                link.communication_key(password)

    def test_missing_psk_runtime_fails_closed(self):
        with mock.patch.object(ssl, "HAS_PSK", False, create=True):
            with self.assertRaisesRegex(link.LinkError, "python_313_with_tls_psk_required"):
                link.tls_context(generated_password())

    def test_probe_reports_interpreter_target_instead_of_host_architecture(self):
        for target in ("win-arm64", "win-amd64", "macosx-11.0-arm64"):
            with self.subTest(target=target), \
                    mock.patch.object(link, "tls_context"), \
                    mock.patch.object(link, "_zeroconf"), \
                    mock.patch.object(link.sysconfig, "get_platform", return_value=target), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(link.main(["probe"]), 0)
            result = json.loads(output.getvalue())
            self.assertTrue(result["tlsPSK"])
            self.assertEqual(result["interpreterPlatform"], target)

    def test_pair_requires_real_local_console(self):
        with mock.patch.object(sys, "stdin", io.StringIO("must-not-read")):
            with self.assertRaisesRegex(link.LinkError, "controlling_local_terminal"):
                link.local_password()

    def test_stdin_limit_and_invalid_json(self):
        for value in ["[1]\n", "broken\n", "x" * (link.MAXIMUM + 1)]:
            with mock.patch.object(sys, "stdin", io.StringIO(value)):
                with self.assertRaisesRegex(link.LinkError, "invalid_stdin"):
                    link.stdin_object()

    def test_addresses_are_bounded_and_scoped(self):
        addresses = ["::", "224.0.0.1", "fe80::1", "fe80::1%2", "::1", "127.0.0.1", "127.0.0.1"]
        values = link._address_candidates(addresses, 1234)
        self.assertEqual(values[0], (socket.AF_INET, ("127.0.0.1", 1234)))
        self.assertIn((socket.AF_INET6, ("fe80::1", 1234, 0, 2)), values)
        self.assertEqual(len(values), 3)

    def test_peer_to_peer_is_explicitly_unsupported(self):
        with self.assertRaisesRegex(link.LinkError, "same_wifi"):
            link.endpoint_candidates({"peerToPeer": True}, time.monotonic() + 1)

    def test_service_resolution_uses_scoped_addresses_and_port(self):
        info = mock.Mock(port=1234)
        info.parsed_scoped_addresses.return_value = ["fe80::1%2", "127.0.0.1"]
        client = mock.Mock()
        client.get_service_info.return_value = info
        module = mock.Mock()
        module.Zeroconf.return_value.__enter__ = mock.Mock(return_value=client)
        module.Zeroconf.return_value.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(link, "_zeroconf", return_value=module):
            result = link.endpoint_candidates({"service": "Auday Fixture"}, time.monotonic() + 1)
        self.assertEqual(result[0], (socket.AF_INET, ("127.0.0.1", 1234)))
        self.assertEqual(client.get_service_info.call_args.args,
                         (link.SERVICE_TYPE, "Auday Fixture." + link.SERVICE_TYPE))
        self.assertLessEqual(client.get_service_info.call_args.kwargs["timeout"], 1000)

    def test_missing_service_does_not_fall_back_to_arbitrary_host(self):
        client = mock.Mock()
        client.get_service_info.return_value = None
        module = mock.Mock()
        module.Zeroconf.return_value.__enter__ = mock.Mock(return_value=client)
        module.Zeroconf.return_value.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(link, "_zeroconf", return_value=module):
            with self.assertRaisesRegex(link.LinkError, "phone_service_not_found"):
                link.endpoint_candidates({"service": "Missing", "host": "127.0.0.1", "port": 1234},
                                         time.monotonic() + 1)

    def test_dns_resolution_has_deadline(self):
        with mock.patch.object(socket, "getaddrinfo", side_effect=lambda *a, **kw: time.sleep(0.4)):
            started = time.monotonic()
            with self.assertRaisesRegex(link.LinkError, "phone_connection_timed_out"):
                link.endpoint_candidates({"host": "fixture.invalid", "port": 1234}, started + 0.05)
            self.assertLess(time.monotonic() - started, 0.3)

    def test_cli_failure_does_not_echo_secret_or_exception(self):
        password = generated_password()
        with mock.patch.object(link, "request", side_effect=RuntimeError(password)), \
             mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"password": password, "request": {"op": "status"}}))), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(link.main(["request"]), 1)
        self.assertNotIn(password, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["error"], "authentication_or_connection_failed")

    def test_invalid_credential_profile(self):
        for profile in ["", "../fixture", "x" * 65, None]:
            with self.assertRaises(credentials.CredentialError):
                credentials._target(profile)


@unittest.skipUnless(HAS_PSK, "Python 3.13+ with TLS-PSK required")
class SnapshotTimeoutTests(unittest.TestCase):
    def commands(self):
        yield [sys.executable, str(ROOT / "scripts/windows_link.py")]
        if sys.platform == "darwin" and shutil.which("swift"):
            from auday import bridge
            yield [str(bridge())]

    def exchange(self, command, port, password, timeout):
        config = {"host": "127.0.0.1", "port": port, "password": password,
                  "request": {"op": "prepareSnapshot"}, "timeout": timeout, "connectTimeout": 0.5}
        result = subprocess.run([*command, "session"], input=json.dumps(config) + "\n",
                                text=True, capture_output=True, timeout=5, check=True)
        return json.loads(result.stdout)

    def test_slow_authenticated_reply_can_outlast_connection_budget(self):
        for command in self.commands():
            with self.subTest(helper=Path(command[-1]).name), PythonPeer(generated_password(), delay=0.8) as peer:
                reply = self.exchange(command, peer.port, peer.password, timeout=3)
                self.assertTrue(reply["ok"])
                self.assertEqual(peer.requests, [{"op": "prepareSnapshot"}])

    def test_accepted_request_that_never_answers_is_distinct_from_failed_connection(self):
        for command in self.commands():
            with self.subTest(helper=Path(command[-1]).name), PythonPeer(generated_password(), delay=3) as peer:
                reply = self.exchange(command, peer.port, peer.password, timeout=1)
                self.assertEqual(reply["error"], "phone_response_timed_out")
                self.assertEqual(peer.requests, [{"op": "prepareSnapshot"}])

    def test_stalled_handshake_does_not_use_the_long_response_budget(self):
        for command in self.commands():
            with self.subTest(helper=Path(command[-1]).name), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                reply = self.exchange(command, listener.getsockname()[1], generated_password(), timeout=10)
                self.assertEqual(reply["error"], "phone_connection_timed_out")


class StreamContract:
    command = None

    def test_audio_stream_forwards_binary_verbatim_across_tls_records(self):
        body = bytes(range(256)) * 8193
        header = json.dumps({"ok": True, "size": len(body)}).encode()
        trailer = b'{"ok":true,"complete":true}'
        frames = (struct.pack(">I", len(header)) + header + body
                  + struct.pack(">I", len(trailer)) + trailer)
        with PythonPeer(generated_password(), raw_response=frames) as peer:
            value = stream_request(peer)
            result = stream_command(value, self.command)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, frames)
            self.assertEqual(peer.requests, [value["request"]])
            self.assertEqual(peer.negotiated, [("TLSv1.2", link.CIPHER)])

    def test_stream_never_forwards_audio_before_authentication(self):
        with PythonPeer(generated_password(), raw_response=b"private-fixture") as peer:
            value = stream_request(peer)
            value["password"] = generated_password()
            result = stream_command(value, self.command)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(peer.requests)
            self.assertNotIn(value["password"].encode(), result.stdout + result.stderr)
            self.assertNotIn(peer.raw_response, result.stdout + result.stderr)
            self.assertFalse(json.loads(result.stdout[4:])["ok"])

    def test_stream_failure_before_output_is_one_frame_and_never_retries(self):
        for delay, error in ((0, "connection_closed"), (1, "phone_connection_timed_out")):
            with self.subTest(error=error), PythonPeer(generated_password(), raw_response=b"", delay=delay) as peer:
                value = stream_request(peer)
                value["timeout"] = 0.25 if delay else 3
                result = stream_command(value, self.command)
                self.assertEqual(result.returncode, 1)
                size, = struct.unpack(">I", result.stdout[:4])
                self.assertEqual(size, len(result.stdout) - 4)
                self.assertEqual(json.loads(result.stdout[4:]), {"ok": False, "error": error})
                self.assertNotIn(peer.password.encode(), result.stderr)
                self.assertEqual(peer.requests, [value["request"]])

    def test_progress_keeps_stream_alive_and_a_late_timeout_never_corrupts_output(self):
        # The total duration exceeds the idle timeout. Only the final stall
        # should terminate the process. The bridge must never reissue the request.
        frames = [b"abc", b"\x00\x01", b"\xff\r\n", b"last", b"part"]
        with PythonPeer(generated_password(), raw_response=b"paced") as peer:
            value = stream_request(peer)
            value["timeout"] = 0.7
            sendall = ssl.SSLSocket.sendall

            def paced(endpoint, data):
                for block in frames:
                    sendall(endpoint, block)
                    peer.stop.wait(0.2)
                peer.stop.wait(2)

            with mock.patch.object(ssl.SSLSocket, "sendall", paced):
                result = stream_command(value, self.command)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"".join(frames))
            self.assertEqual(peer.requests, [value["request"]])


@unittest.skipUnless(HAS_PSK and sys.platform == "darwin" and shutil.which("swift"),
                     "Requires the macOS bridge and Python 3.13 TLS-PSK test peer")
class MacAudioStreamTests(StreamContract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from auday import bridge
        cls.command = [str(bridge())]

    def test_unrelated_operation_is_rejected_before_keychain_or_transport(self):
        result = stream_command({"request": {"op": "status"}}, self.command)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(struct.unpack(">I", result.stdout[:4])[0], len(result.stdout) - 4)
        self.assertEqual(json.loads(result.stdout[4:]), {"ok": False, "error": "invalid_request"})


@unittest.skipUnless(HAS_PSK, "Python 3.13+ with TLS-PSK required")
class WindowsPSKTests(StreamContract, unittest.TestCase):
    def call(self, peer, password=None, payload=None, timeout=2):
        return link.request({"host": "127.0.0.1", "port": peer.port},
                            password or peer.password, payload or {"op": "status"}, timeout)

    def test_stream_drops_broken_pipe_without_retrying(self):
        with PythonPeer(generated_password(), raw_response=b"payload") as peer:
            value = stream_request(peer)
            with mock.patch.object(link, "endpoint_candidates",
                                   return_value=[(socket.AF_INET, ("127.0.0.1", peer.port))] * 2), \
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps(value))):
                output = mock.Mock()
                output.write.side_effect = BrokenPipeError()
                self.assertEqual(link.stream(output), 1)
                self.assertEqual(output.write.call_count, 1)
                self.assertEqual(peer.requests, [value["request"]])

    def test_real_tls_psk_and_identity(self):
        with PythonPeer(generated_password()) as peer:
            response = self.call(peer)
            self.assertTrue(response["ok"])
            self.assertEqual(response["transport"], {"tlsVersion": "0x0303", "cipherSuite": "0xccac"})
            self.assertEqual(peer.identities, [link.IDENTITY])
            self.assertEqual(peer.negotiated, [("TLSv1.2", link.CIPHER)])
            self.assertEqual(peer.requests, [{"op": "status"}])

    def test_tls_configuration_has_no_certificate_or_downgrade_fallback(self):
        context = link.tls_context(generated_password())
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(context.maximum_version, ssl.TLSVersion.TLSv1_2)
        suites = [row["name"] for row in context.get_ciphers() if row["protocol"] != "TLSv1.3"]
        self.assertEqual(suites, [link.CIPHER])
        self.assertIsNone(context.keylog_filename)

    def test_wrong_password_releases_no_request(self):
        with PythonPeer(generated_password()) as peer:
            with self.assertRaisesRegex(link.LinkError, "phone_authentication_failed|authentication_or_connection_failed"):
                self.call(peer, generated_password())
            self.assertEqual(peer.requests, [])

    def test_plaintext_is_not_accepted(self):
        with PythonPeer(generated_password()) as peer:
            with socket.create_connection(("127.0.0.1", peer.port), timeout=1) as client:
                data = b'{"op":"status"}'
                client.sendall(struct.pack(">I", len(data)) + data)
                try:
                    result = client.recv(4096)
                except OSError:
                    result = b""
                self.assertNotIn(b"access", result)
            self.assertEqual(peer.requests, [])

    def test_large_response(self):
        response = {"ok": True, "text": "x" * 1500000}
        with PythonPeer(generated_password(), response=response) as peer:
            self.assertEqual(self.call(peer)["text"], response["text"])

    def test_frame_limits_truncation_and_invalid_json(self):
        frames = [(struct.pack(">I", 0), "invalid_frame_size"),
                  (struct.pack(">I", link.MAXIMUM + 1), "invalid_frame_size"),
                  (struct.pack(">I", 8) + b"{}", "connection_closed"),
                  (struct.pack(">I", 3) + b"bad", "invalid_response"),
                  (struct.pack(">I", 2) + b"[]", "invalid_response")]
        for frame, error in frames:
            with self.subTest(error=error), PythonPeer(generated_password(), raw_response=frame) as peer:
                with self.assertRaisesRegex(link.LinkError, error):
                    self.call(peer)

    def test_request_limit_prevents_connection(self):
        with PythonPeer(generated_password()) as peer:
            with self.assertRaisesRegex(link.LinkError, "request_too_large"):
                self.call(peer, payload={"padding": "x" * link.MAXIMUM})
            self.assertEqual(peer.requests, [])

    def test_read_timeout_does_not_resend(self):
        with PythonPeer(generated_password(), delay=1) as peer:
            started = time.monotonic()
            with self.assertRaisesRegex(link.LinkError, "phone_connection_timed_out"):
                self.call(peer, timeout=0.15)
            self.assertLess(time.monotonic() - started, 0.7)
            self.assertEqual(len(peer.requests), 1)

    @unittest.skipUnless(sys.platform == "darwin", "macOS native handshake")
    def test_mac_peer_distinguishes_failed_handshake_from_timeout(self):
        from auday import bridge
        with PythonPeer(generated_password()) as peer:
            request = {"host": "127.0.0.1", "port": peer.port, "password": generated_password(),
                       "request": {"op": "status"}, "timeout": 3}
            result = subprocess.run([str(bridge()), "request"], input=json.dumps(request) + "\n",
                                    capture_output=True, text=True, timeout=8)
            self.assertEqual(json.loads(result.stdout)["error"], "phone_authentication_failed")
            self.assertFalse(peer.requests)

    def test_unreachable_address_and_failed_tls_are_distinct(self):
        target = {"host": "127.0.0.1", "port": 1}
        with mock.patch.object(socket, "socket") as tcp:
            tcp.return_value.connect.side_effect = ConnectionRefusedError()
            with self.assertRaisesRegex(link.LinkError, "phone_unreachable"):
                link.request(target, generated_password(), {"op": "status"})
            tcp.return_value.connect.side_effect = None
            with mock.patch.object(ssl.SSLContext, "wrap_socket", side_effect=ssl.SSLError("synthetic")):
                with self.assertRaisesRegex(link.LinkError, "phone_authentication_failed"):
                    link.request(target, generated_password(), {"op": "status"})

    def test_failed_first_address_falls_back(self):
        with PythonPeer(generated_password()) as peer:
            dead = socket.socket()
            dead.bind(("127.0.0.1", 0))
            dead_port = dead.getsockname()[1]
            dead.close()
            candidates = [(socket.AF_INET, ("127.0.0.1", dead_port)),
                          (socket.AF_INET, ("127.0.0.1", peer.port))]
            with mock.patch.object(link, "endpoint_candidates", return_value=candidates):
                self.assertTrue(self.call(peer)["ok"])

    def test_session_remembers_the_address_that_answered(self):
        with PythonPeer(generated_password()) as peer:
            dead = socket.socket()
            dead.bind(("127.0.0.1", 0))
            candidates = [(socket.AF_INET, ("127.0.0.1", dead.getsockname()[1])),
                          (socket.AF_INET, ("127.0.0.1", peer.port))]
            dead.close()
            resolved = {}
            with mock.patch.object(link, "endpoint_candidates", return_value=candidates) as lookup:
                for _ in range(3):
                    self.assertTrue(link.request({"service": "synthetic"}, peer.password,
                                                 {"op": "status"}, 2, resolved)["ok"])
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(list(resolved.values()), [[candidates[1], candidates[0]]])
            self.assertEqual(len(peer.requests), 3)

    def test_session_finds_the_phone_again_after_its_address_changes(self):
        password, resolved = generated_password(), {}
        # The old address accepts TCP and then never answers, on every OS. A
        # closed port is refused at once on macOS but only after about two
        # seconds of retries on Windows, which once used up the whole deadline.
        silent = socket.socket()
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        self.addCleanup(silent.close)
        old = [(socket.AF_INET, silent.getsockname())]
        with PythonPeer(password) as second:
            new = [(socket.AF_INET, ("127.0.0.1", second.port))]
            with mock.patch.object(link, "endpoint_candidates", return_value=new):
                link.request({"service": "synthetic"}, password, {"op": "status"}, 2, resolved)
            key = next(iter(resolved))
            resolved[key] = old
            started = time.monotonic()
            with mock.patch.object(link, "endpoint_candidates", return_value=new) as lookup:
                self.assertTrue(link.request({"service": "synthetic"}, password, {"op": "status"}, 2, resolved)["ok"])
            self.assertLess(time.monotonic() - started, 1.9)
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(resolved, {key: new})
        with mock.patch.object(link, "endpoint_candidates", return_value=new):
            with self.assertRaises(link.LinkError):
                link.request({"service": "synthetic"}, password, {"op": "status"}, 1, resolved)
        self.assertEqual(resolved, {})

    def test_session_reads_the_saved_secret_once_and_again_after_a_failure(self):
        password = generated_password()
        with PythonPeer(password) as peer:
            def line(request):
                return json.dumps({"profile": "synthetic", "host": "127.0.0.1", "port": peer.port,
                                   "request": request, "timeout": 2}).encode() + b"\n"

            requests = line({"op": "status"}) * 2 + line([]) + line({"op": "status"})
            with mock.patch.object(link, "read_secret", return_value=password) as read, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(link.session(io.BytesIO(requests)), 0)
            replies = [json.loads(row) for row in output.getvalue().splitlines()]
            self.assertEqual([row["ok"] for row in replies], [True, True, False, True])
            self.assertEqual(replies[2]["error"], "missing_request")
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(peer.requests), 3)
            self.assertNotIn(password, output.getvalue())

    def test_cli_json_stdin_contract(self):
        password = generated_password()
        with PythonPeer(password) as peer:
            result = subprocess.run([sys.executable, str(ROOT / "scripts/windows_link.py"), "request"],
                                    input=json.dumps({"password": password, "host": "127.0.0.1", "port": peer.port,
                                                      "request": {"op": "status"}, "timeout": 2}),
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertTrue(json.loads(result.stdout)["ok"])
            self.assertNotIn(password, result.stdout + result.stderr)

    @unittest.skipUnless(socket.has_ipv6, "IPv6 unavailable on host")
    def test_ipv6_loopback_connection(self):
        try:
            peer = PythonPeer(generated_password(), family=socket.AF_INET6).__enter__()
        except OSError:
            self.skipTest("IPv6 loopback unavailable on host")
        try:
            result = link.request({"host": "::1", "port": peer.port}, peer.password, {"op": "status"}, 2)
            self.assertTrue(result["ok"])
        finally:
            peer.__exit__()


@unittest.skipUnless(HAS_PSK and os.environ.get("AUDAY_TEST_MDNS") == "1",
                     "Set AUDAY_TEST_MDNS=1 for synthetic multicast discovery")
class WindowsMDNSTests(unittest.TestCase):
    def test_discover_resolve_and_authenticate_synthetic_service(self):
        from zeroconf import Zeroconf, ServiceInfo, IPVersion
        import zeroconf
        name = "Auday Synthetic " + uuid.uuid4().hex[:8]

        def real_discovery_socket(**options):
            # Keep this same-host fixture independent of macOS hosted VMs'
            # virtual LAN interfaces by using real IPv4 multicast on loopback.
            # Windows still exercises the production
            # All-interfaces configuration; no discovery answers are mocked.
            if sys.platform == "darwin":
                options.update(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only)
            return Zeroconf(**options)

        with PythonPeer(generated_password()) as peer, \
             real_discovery_socket(ip_version=IPVersion.All) as browser, \
             mock.patch.object(zeroconf, "Zeroconf", side_effect=real_discovery_socket):
            info = ServiceInfo(link.SERVICE_TYPE, name + "." + link.SERVICE_TYPE,
                               server="auday-synthetic-" + uuid.uuid4().hex + ".local.",
                               addresses=[socket.inet_aton("127.0.0.1")], port=peer.port)
            browser.register_service(info)
            try:
                self.assertIn(name, link.discover()["services"])
                response = link.request({"service": name}, peer.password, {"op": "status"}, timeout=5)
                self.assertTrue(response["ok"])
            finally:
                browser.unregister_service(info)


@unittest.skipUnless(HAS_PSK and sys.platform == "darwin" and shutil.which("swift"),
                     "Requires macOS Swift synthetic peer and Python 3.13 TLS-PSK")
class ApplePSKInteropTests(unittest.TestCase):
    def test_existing_apple_network_peer_hkdf_protocol_and_scope(self):
        from make_fixture import make
        from native_peer import peer_binary
        password = generated_password()
        with tempfile.TemporaryDirectory(prefix="auday-apple-interop-") as directory:
            make(Path(directory) / "source")
            server = subprocess.Popen([str(peer_binary())], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                server.stdin.write(json.dumps({"root": str(Path(directory) / "source"), "password": password,
                                               "access": "text-only-read-only"}) + "\n")
                server.stdin.flush()
                import select
                self.assertTrue(select.select([server.stdout], [], [], 15)[0])
                ready = json.loads(server.stdout.readline())
                endpoint = {"host": "127.0.0.1", "port": ready["port"]}
                response = link.request(endpoint, password, {"op": "status"}, timeout=5)
                self.assertTrue(response["ok"])
                self.assertEqual(response["access"], "text-only-read-only")
                self.assertEqual(response["transport"], {"tlsVersion": "0x0303", "cipherSuite": "0xccac"})
                self.assertEqual(link.request(endpoint, password, {"op": "delete", "id": "memory-1"})["error"],
                                 "read_only_operation_not_supported")
                self.assertFalse(link.request(endpoint, password, {"op": "audio", "id": "audio-demo"})["ok"])
                with self.assertRaises(link.LinkError):
                    link.request(endpoint, generated_password(), {"op": "status"}, timeout=2)
            finally:
                server.terminate()
                server.communicate(timeout=5)


@unittest.skipUnless(sys.platform == "win32" and os.environ.get("AUDAY_TEST_CREDENTIALS") == "1",
                     "Set AUDAY_TEST_CREDENTIALS=1 on Windows for disposable Credential Manager test")
class WindowsCredentialTests(unittest.TestCase):
    def test_synthetic_secret_roundtrip_update_and_scoped_delete(self):
        profile = "synthetic-test-" + uuid.uuid4().hex
        password, updated = generated_password(), generated_password()
        saved = False
        try:
            credentials.save_secret(password, profile)
            saved = True
            self.assertEqual(credentials.read_secret(profile), password)
            credentials.save_secret(updated, profile)
            self.assertEqual(credentials.read_secret(profile), updated)
        finally:
            if saved:
                credentials.delete_secret(profile)
        with self.assertRaisesRegex(credentials.CredentialError, "pair_on_local_terminal_first"):
            credentials.read_secret(profile)


if __name__ == "__main__":
    unittest.main(verbosity=2)
