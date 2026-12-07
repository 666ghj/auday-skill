"""Pairing secret storage, with no plaintext fallback.

Windows uses the current user's Credential Manager; Linux uses the
freedesktop.org Secret Service through `secret-tool`. macOS keeps using the
native Keychain through the Swift link, so this module deliberately refuses
rather than inventing a second, weaker storage path there.

The communication secret never appears in a command argument: the Linux
backend writes it to the helper's stdin and reads it back from stdout.
"""

import re
import shutil
import subprocess
import sys

SERVICE = "ai.auday.workflow-link.experimental"
SECRET_TOOL = "secret-tool"
# A refused helper call must not hang a pairing prompt or a sync.
HELPER_TIMEOUT = 15


class CredentialError(Exception):
    pass


def backend():
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "secret-service"
    raise CredentialError("pairing_secret_storage_unsupported_on_this_platform")


def _target(profile):
    if not isinstance(profile, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", profile):
        raise CredentialError("invalid_profile_name")
    return SERVICE + "/" + profile


def _secret_tool():
    """Return the Secret Service helper, or explain what the host is missing."""
    tool = shutil.which(SECRET_TOOL)
    if not tool:
        raise CredentialError("secret_service_helper_missing_install_libsecret_tools")
    return tool


def _run(arguments, data=None):
    result = subprocess.run(
        [_secret_tool(), *arguments],
        input=data,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=HELPER_TIMEOUT,
    )
    return result


def _save_secret_service(password, profile):
    _target(profile)
    result = _run(
        ["store", "--label", "Auday workflow link", "service", SERVICE, "profile", profile],
        data=password + "\n",
    )
    if result.returncode != 0:
        # `secret-tool` fails when no unlocked collection is available, which is
        # the ordinary state of a headless or unelevated SSH session.
        raise CredentialError("secret_service_store_failed_run_on_local_desktop_session")


def _read_secret_service(profile):
    _target(profile)
    result = _run(["lookup", "service", SERVICE, "profile", profile])
    if result.returncode != 0:
        raise CredentialError("pair_on_local_terminal_first")
    secret = result.stdout.rstrip("\n")
    if not 0 < len(secret.encode("utf-8")) <= 2560:
        raise CredentialError("pair_on_local_terminal_first")
    return secret


def _delete_secret_service(profile):
    _target(profile)
    result = _run(["clear", "service", SERVICE, "profile", profile])
    if result.returncode != 0:
        raise CredentialError("secret_service_delete_failed")


def _windows_api():
    import ctypes
    from ctypes import wintypes

    if sys.platform != "win32":
        raise CredentialError("windows_credential_manager_required")

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(wintypes.BYTE)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
    api.CredWriteW.restype = wintypes.BOOL
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(ctypes.POINTER(Credential))]
    api.CredReadW.restype = wintypes.BOOL
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredDeleteW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    return ctypes, wintypes, Credential, api


def _save_windows(password, profile):
    ctypes, wintypes, Credential, api = _windows_api()
    target = _target(profile)
    data = password.encode("utf-8")
    if not data or len(data) > 2560:
        raise CredentialError("invalid_credential")
    buffer = (wintypes.BYTE * len(data)).from_buffer_copy(data)
    credential = Credential(Type=1, TargetName=target, CredentialBlobSize=len(data),
                            CredentialBlob=buffer, Persist=2, UserName=profile)
    try:
        if not api.CredWriteW(ctypes.byref(credential), 0):
            raise CredentialError("credential_manager_save_failed")
    finally:
        ctypes.memset(buffer, 0, len(data))


def _read_windows(profile):
    ctypes, _, Credential, api = _windows_api()
    target = _target(profile)
    pointer = ctypes.POINTER(Credential)()
    if not api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        raise CredentialError("pair_on_local_terminal_first")
    try:
        credential = pointer.contents
        size = credential.CredentialBlobSize
        if not credential.CredentialBlob or not 0 < size <= 2560:
            raise CredentialError("invalid_credential")
        try:
            return ctypes.string_at(credential.CredentialBlob, size).decode("utf-8")
        except UnicodeError:
            raise CredentialError("invalid_credential") from None
    finally:
        if pointer.contents.CredentialBlob and pointer.contents.CredentialBlobSize <= 2560:
            ctypes.memset(pointer.contents.CredentialBlob, 0, pointer.contents.CredentialBlobSize)
        api.CredFree(pointer)


def _delete_windows(profile):
    ctypes, _, _, api = _windows_api()
    if not api.CredDeleteW(_target(profile), 1, 0):
        raise CredentialError("credential_manager_delete_failed")


def save_secret(password, profile):
    if backend() == "windows":
        _save_windows(password, profile)
    else:
        _save_secret_service(password, profile)


def read_secret(profile):
    if backend() == "windows":
        return _read_windows(profile)
    return _read_secret_service(profile)


def delete_secret(profile):
    """Used only to clean up an explicitly chosen disposable test credential."""
    if backend() == "windows":
        _delete_windows(profile)
    else:
        _delete_secret_service(profile)
