"""Start, check, talk to and stop the Open Computer Use helper (`ocu mcp`, MCP over stdio)."""
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from . import SERVER_NAME, UPSTREAM_VERSION, __version__, tools

START_TIMEOUT = 30.0
CALL_TIMEOUT = 60.0
CANCEL_GRACE = 2.0
PROTOCOL_VERSION = "2025-03-26"
CREATE_SUSPENDED = 0x00000004

UNCERTAIN = ("The outcome is uncertain: run get_app_state to see what happened before trying again. "
             "Nothing is retried automatically.")


class HelperError(Exception):
    pass


class Cancelled(Exception):
    pass


def _windows_resume_function():
    import ctypes
    from ctypes import wintypes

    # Popen closes the initial thread handle. Resume via the process handle.
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]
    resume.restype = ctypes.c_long
    return resume


class _WindowsJob:  # pragma: no cover - Windows only
    """A Job Object that ends the helper and everything it started (PowerShell) together."""

    def __init__(self, process, *, resume=False):
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self.kernel32 = kernel32
        self.handle = kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError("CreateJobObjectW failed")

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount",
                        "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        process_handle = None
        try:
            if not kernel32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise OSError("SetInformationJobObject failed")
            access = 0x0001 | 0x0100  # TERMINATE | SET_QUOTA
            if resume:
                access |= 0x0800  # SUSPEND_RESUME
            process_handle = kernel32.OpenProcess(access, False, process.pid)
            if not process_handle or not kernel32.AssignProcessToJobObject(self.handle, process_handle):
                raise OSError("AssignProcessToJobObject failed")
            if resume and _windows_resume_function()(process_handle) < 0:
                raise OSError("NtResumeProcess failed")
        except Exception:
            kernel32.CloseHandle(self.handle)
            self.handle = None
            raise
        finally:
            if process_handle:
                kernel32.CloseHandle(process_handle)

    def terminate(self):
        if self.handle:
            self.kernel32.TerminateJobObject(self.handle, 1)
            self.kernel32.CloseHandle(self.handle)
            self.handle = None


def _stop_posix_group(process):
    # Keep the leader unreaped until the final signal and process-table check.
    # Its PID pins the identity of the group even after the leader exits.
    deadline = time.monotonic() + 2
    while True:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            break
        rows = subprocess.run(
            ["/bin/ps", "-ax", "-o", "pgid=,stat="], capture_output=True, text=True,
            check=True, timeout=2, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        ).stdout.splitlines()
        if not any(group == str(process.pid) and state[0] not in "XZ"
                   for group, state in (row.split() for row in rows if row.strip())):
            break
        if time.monotonic() >= deadline:
            raise HelperError("The helper process group did not stop. " + UNCERTAIN)
        time.sleep(0.05)
    process.wait(timeout=2)


class Helper:
    """One running helper process. Not shared between chats: the wrapper starts a new one when
    another chat takes the desktop, so no chat ever sees another's app state."""

    def __init__(self, payload, environ=None, log=None):
        self.payload = payload
        self.environ = os.environ if environ is None else environ
        self.log = log or (lambda message: None)
        self.private_dir = tempfile.mkdtemp(prefix="ocua-")
        self.process = None
        self._job = None
        self._stop_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._write_lock = threading.Lock()
        self._slots = {}
        self._slots_lock = threading.Lock()
        self._alive = False
        self.server_info = None

    # -- process lifetime -------------------------------------------------
    def start(self):
        from .payload import helper_environment

        try:
            manifest = self.payload.verify()
            env = helper_environment(self.payload.target, self.environ, self.private_dir, self.payload.namespace())
            args = [str(self.payload.executable)] + manifest["args"]
            kwargs = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, cwd=self.private_dir)
            if sys.platform == "win32":  # pragma: no cover - Windows only
                kwargs["creationflags"] = 0x08000000 | 0x00000200 | CREATE_SUSPENDED
            else:
                kwargs["start_new_session"] = True
            self.process = subprocess.Popen(args, **kwargs)
            if sys.platform == "win32":  # pragma: no cover - Windows only
                self._job = _WindowsJob(self.process, resume=True)
            self._alive = True
            threading.Thread(target=self._read_stdout, args=(self.process.stdout,), daemon=True).start()
            self._handshake()
        except OSError:
            self.stop()
            raise HelperError("The helper could not be started safely. Run setup_status for details.") from None
        except Exception:
            self.stop()
            raise
        return self

    def _handshake(self):
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": SERVER_NAME, "version": __version__},
        }, timeout=START_TIMEOUT)
        info = result.get("serverInfo") or {}
        if not isinstance(info, dict) or info.get("version") != UPSTREAM_VERSION:
            raise HelperError("The helper reports an unexpected version. "
                              "Reinstall Open Computer Use for Biorouter.")
        self.server_info = info
        self.notify("notifications/initialized", {})
        listed = self.request("tools/list", {}, timeout=START_TIMEOUT)
        problems = tools.schema_mismatches(listed.get("tools") or [])
        if problems:
            raise HelperError("The helper's tools do not match the pinned contract. Reinstall Open Computer Use for Biorouter.")

    @property
    def alive(self):
        # The stdout reader detects a closed pipe. Polling could reap the POSIX group leader.
        return self._alive

    def stop(self):
        with self._stop_lock:
            self._alive = False
            try:
                process = self.process
                if process is not None:
                    if sys.platform != "win32":
                        _stop_posix_group(process)
                    else:
                        if self._job is not None:
                            self._job.terminate()
                            self._job = None
                        elif process.poll() is None:
                            process.kill()
                        if process.poll() is None:
                            process.wait(timeout=2)
                    self.process = None
                shutil.rmtree(self.private_dir, ignore_errors=True)
            finally:
                self._fail_pending("The helper stopped. " + UNCERTAIN)

    # -- protocol ---------------------------------------------------------
    def _read_stdout(self, stream):
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                self.log("helper wrote a line that is not JSON")
                continue
            if not isinstance(message, dict):
                continue
            request_id = message.get("id")
            if type(request_id) is int and ("result" in message or "error" in message):
                with self._slots_lock:
                    slot = self._slots.get(request_id)
                if slot is not None:
                    slot["message"] = message
                    slot["event"].set()
            elif type(request_id) in (int, str) and "method" in message:
                try:
                    self._send({"jsonrpc": "2.0", "id": request_id,
                                "error": {"code": -32601, "message": "not supported"}})
                except HelperError:
                    break
        self._alive = False
        self._fail_pending("The helper stopped unexpectedly. " + UNCERTAIN)

    def _fail_pending(self, reason):
        with self._slots_lock:
            slots = list(self._slots.values())
        for slot in slots:
            if not slot["event"].is_set():
                slot["failure"] = reason
                slot["event"].set()

    def _send(self, message):
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError, AttributeError):
                raise HelperError("The helper is not running. " + UNCERTAIN) from None

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout=CALL_TIMEOUT, cancel=None):
        """Send one request and wait. On a timeout the helper is ended (no replay); on a cancel
        the helper is told, given CANCEL_GRACE seconds, then ended; late results are dropped."""
        if not self.alive:
            raise HelperError("The helper is not running.")
        request_id = next(self._ids)
        slot = {"event": threading.Event(), "message": None, "failure": None}
        with self._slots_lock:
            self._slots[request_id] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            deadline = time.monotonic() + timeout
            while not slot["event"].wait(0.05):
                if cancel is not None and cancel.is_set():
                    self._cancel(request_id, slot)
                    raise Cancelled()
                if time.monotonic() >= deadline:
                    self.log(f"{method} timed out after {timeout:.0f}s; ending the helper")
                    self.stop()
                    raise HelperError(f"The helper did not answer within {timeout:.0f} seconds and was "
                                      "stopped. " + UNCERTAIN)
            if slot["failure"]:
                raise HelperError(slot["failure"])
            message = slot["message"]
            if "error" in message:
                raise HelperError("The helper refused the request. " + UNCERTAIN)
            result = message.get("result")
            if not isinstance(result, dict):
                raise HelperError("The helper returned an invalid response. " + UNCERTAIN)
            return result
        finally:
            with self._slots_lock:
                self._slots.pop(request_id, None)

    def _cancel(self, request_id, slot):
        """Tell the helper, then make sure it has settled within CANCEL_GRACE seconds.

        The helper answers nothing for a call it cancelled (measured), so a ping is the settle
        probe: it answers once the cancelled operation has stopped. No answer ends the helper.
        """
        try:
            self.notify("notifications/cancelled", {"requestId": request_id, "reason": "cancelled by the host"})
        except HelperError:
            return
        if slot["event"].wait(0.05):
            return
        probe_id = next(self._ids)
        probe = {"event": threading.Event(), "message": None, "failure": None}
        with self._slots_lock:
            self._slots[probe_id] = probe
        try:
            self._send({"jsonrpc": "2.0", "id": probe_id, "method": "ping", "params": {}})
            settled = probe["event"].wait(CANCEL_GRACE) and probe["message"] is not None
        except HelperError:
            settled = False
        finally:
            with self._slots_lock:
                self._slots.pop(probe_id, None)
        if not settled:
            self.log("the helper did not settle a cancelled call; ending it")
            self.stop()

    def call_tool(self, name, arguments, timeout=CALL_TIMEOUT, cancel=None):
        return self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout, cancel=cancel)


def run_cli(payload, environ, arguments, timeout=30.0):
    """Run one helper CLI command (`doctor --json`, `doctor`) with the scrubbed environment."""
    from .payload import helper_environment

    payload.verify()
    private_dir = tempfile.mkdtemp(prefix="ocua-cli-")
    try:
        env = helper_environment(payload.target, environ, private_dir, payload.namespace())
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      env=env, cwd=private_dir)
        windows = sys.platform == "win32"
        if windows:  # pragma: no cover - Windows only
            kwargs["creationflags"] = 0x08000000 | CREATE_SUSPENDED  # CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        with subprocess.Popen([str(payload.executable), *arguments], **kwargs) as process:
            job = None
            try:
                if windows:
                    job = _WindowsJob(process, resume=True)
                out, _ = process.communicate(timeout=timeout)
            except BaseException:
                if not windows:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                elif job is None and process.poll() is None:
                    process.kill()
                raise
            finally:
                if job is not None:
                    job.terminate()
            return process.returncode, out.decode("utf-8", "replace"), ""
    finally:
        shutil.rmtree(private_dir, ignore_errors=True)
