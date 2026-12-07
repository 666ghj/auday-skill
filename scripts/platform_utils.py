"""Small OS adapters shared by the desktop client and local model runtimes."""

from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def is_windows():
    return sys.platform == "win32"


def is_linux():
    return sys.platform.startswith("linux")


def _user_home():
    try:
        return Path.home()
    except RuntimeError:
        # Service accounts and stripped environments may define no home folder.
        raise ValueError("home_directory_unavailable: pass --home or set AUDAY_HOME") from None


def default_home():
    """Hidden per-user application directory: runtimes, caches, models and the
    saved data-root setting. Earlier versions also kept archives here."""
    if is_windows():
        local = os.environ.get("LOCALAPPDATA")
        return (Path(local) if local else _user_home() / "AppData" / "Local") / "AudayWorkflow"
    if is_linux():
        # XDG Base Directory Specification. An empty or relative value is
        # ignored rather than joined, as the specification itself requires.
        data = os.environ.get("XDG_DATA_HOME", "")
        base = Path(data) if data.startswith("/") else _user_home() / ".local" / "share"
        return base / "AudayWorkflow"
    return _user_home() / "Library" / "Application Support" / "AudayWorkflow"


def visible_home():
    """Default archive location the user can find: a folder in their home
    directory, outside Documents/Desktop folders that iCloud or OneDrive often sync."""
    return _user_home() / "Auday"


RUNTIME_ROOT_VARIABLE = "AUDAY_RUNTIME_ROOT"


def saved_data_root_text():
    """First line of the `data-root` setting, or None when nothing is saved."""
    try:
        text = (default_home() / "data-root").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    # The entrypoints read exactly the first line, so this does too.
    return text.split("\n", 1)[0].rstrip("\r") or None


def support_root(root):
    """Where a data root keeps runtimes, caches and models.

    bootstrap.sh and bootstrap.ps1 decide this before Python exists and pass
    their decision in AUDAY_RUNTIME_ROOT, so the client never disagrees with
    the runtime it is running from. Without an entrypoint (auday.py called
    directly, or tests) the same rule is applied here: a root that already has
    its own Python runtime keeps using it; otherwise the default and saved
    archive locations hold only the archive, with their machinery in the
    hidden application directory; any other root is self-contained.
    """
    chosen = os.environ.get(RUNTIME_ROOT_VARIABLE)
    if chosen and Path(chosen).is_absolute():
        return Path(chosen).resolve()
    resolved = Path(root).expanduser().resolve()
    if (resolved / "runtime" / "python").is_dir():
        return resolved
    try:
        application = default_home().expanduser().resolve()
        archives = [visible_home()]
        saved = saved_data_root_text()
    except (OSError, ValueError):
        # Without a home folder there is no default or saved location, so the
        # explicit root is self-contained.
        return resolved
    if saved and Path(saved).is_absolute():
        archives.append(Path(saved))
    if resolved != application and any(resolved == path.expanduser().resolve() for path in archives):
        return application
    return resolved


def venv_python(directory):
    return Path(directory) / ("Scripts/python.exe" if is_windows() else "bin/python")


def lock_file(stream, blocking=True):
    """Take an exclusive lock, with consistent contention errors on both OSes."""
    if not is_windows():
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    import msvcrt
    while True:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(error, "winerror", None) not in (33, 36):
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "library_operation_busy") from None
            time.sleep(0.05)


def unlock_file(stream):
    if is_windows():
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def exclusive_file_lock(path, blocking=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+b") as stream:
        lock_file(stream, blocking=blocking)
        try:
            yield stream
        finally:
            unlock_file(stream)


def _restrict_windows_directory(path):
    """Protect an application-owned directory for this user and Local System."""
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    security.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    security.OpenProcessToken.restype = wintypes.BOOL
    security.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    security.GetTokenInformation.restype = wintypes.BOOL
    security.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    security.ConvertSidToStringSidW.restype = wintypes.BOOL
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    security.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    security.SetFileSecurityW.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    sid_text = wintypes.LPWSTR()
    descriptor = ctypes.c_void_p()
    try:
        if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            raise OSError("private_directory_token_unavailable")
        size = wintypes.DWORD()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not 0 < size.value < 1024 * 1024:
            raise OSError("private_directory_token_invalid")
        buffer = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise OSError("private_directory_user_unavailable")
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
        if not security.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise OSError("private_directory_user_invalid")
        sddl = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;" + sid_text.value + ")"
        if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise OSError("private_directory_acl_invalid")
        if not security.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise OSError("private_directory_acl_failed")
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
        if sid_text:
            kernel.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))
        if token:
            kernel.CloseHandle(token)


def secure_directory(path):
    """Create/protect a dedicated application directory, never a general parent."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if is_windows():
        _restrict_windows_directory(path)
    else:
        path.chmod(0o700)
    return path


def start_process(command, **kwargs):
    if is_windows():
        kwargs.pop("start_new_session", None)
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs.setdefault("start_new_session", True)
    return subprocess.Popen(command, **kwargs)


def stop_process(process, timeout=5):
    if process.poll() is not None:
        return
    if is_windows():
        # Use the OS executable directly; user PATH may be intentionally empty.
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    process.wait(timeout=timeout)


def physical_memory_bytes():
    if is_windows():
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in (
                    "total_physical", "available_physical", "total_page", "available_page",
                    "total_virtual", "available_virtual", "available_extended",
                )
            ]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if not ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("physical_memory_unavailable")
        return status.total_physical
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"],
                                capture_output=True, text=True, check=True, timeout=10)
        return int(result.stdout.strip())
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
