"""Windows API bindings preserve native handles and clean up on failure."""
import ctypes
import sys
from types import SimpleNamespace

import pytest

from opencomputeruseagent import helper, procs


class Function:
    def __init__(self, implementation=lambda *args: 1):
        self.implementation = implementation
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.implementation(*args)


def kernel():
    names = ("CreateToolhelp32Snapshot", "Process32FirstW", "Process32NextW", "OpenProcess",
             "QueryFullProcessImageNameW", "CloseHandle", "CreateJobObjectW", "SetInformationJobObject",
             "AssignProcessToJobObject", "TerminateJobObject")
    return SimpleNamespace(**{name: Function() for name in names})


def test_process_snapshot_uses_handle_types_and_closes_snapshot(monkeypatch):
    api = kernel()
    handle = 0x123456789
    api.CreateToolhelp32Snapshot.implementation = lambda *args: handle
    api.Process32FirstW.implementation = lambda *args: 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: api, raising=False)
    assert procs._windows() == []
    assert api.CloseHandle.calls == [(handle,)]
    assert api.Process32FirstW.argtypes[0] is ctypes.wintypes.HANDLE
    assert api.QueryFullProcessImageNameW.argtypes[0] is ctypes.wintypes.HANDLE
    assert api.CloseHandle.argtypes[0] is ctypes.wintypes.HANDLE


@pytest.mark.parametrize("failed_call", ["SetInformationJobObject", "OpenProcess", "AssignProcessToJobObject"])
def test_job_failure_closes_all_acquired_handles(monkeypatch, failed_call):
    api = kernel()
    job_handle, process_handle = 0x123456789, 0x23456789a
    api.CreateJobObjectW.implementation = lambda *args: job_handle
    api.OpenProcess.implementation = lambda *args: process_handle
    getattr(api, failed_call).implementation = lambda *args: 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: api, raising=False)
    with pytest.raises(OSError):
        helper._WindowsJob(SimpleNamespace(pid=42))
    closed = [call[0] for call in api.CloseHandle.calls]
    assert job_handle in closed
    assert (process_handle in closed) == (failed_call == "AssignProcessToJobObject")
    assert api.AssignProcessToJobObject.argtypes == [ctypes.wintypes.HANDLE, ctypes.wintypes.HANDLE]


def test_stop_closes_job_even_after_parent_exits(monkeypatch):
    monkeypatch.setattr(helper, "sys", SimpleNamespace(platform="win32"))
    instance = helper.Helper(SimpleNamespace())
    instance.process = SimpleNamespace(poll=lambda: 0)
    job = SimpleNamespace(terminate=Function())
    instance._job = job
    instance.stop()
    assert len(job.terminate.calls) == 1
    assert instance._job is None


@pytest.mark.parametrize("failure", [None, "assign", "resume"])
def test_readiness_is_suspended_until_assigned_to_its_job(monkeypatch, failure):
    events = []
    api = kernel()
    job_handle, process_handle = 0x123456789, 0x23456789a
    api.CreateJobObjectW.implementation = lambda *_: job_handle
    api.OpenProcess.implementation = lambda *_: process_handle

    def assign(*args):
        events.append("assign")
        assert args == (job_handle, process_handle)
        return failure != "assign"

    def resume(handle):
        events.append("resume")
        assert handle == process_handle
        if failure == "resume":
            return -1
        events.append("child spawned")
        return 0

    api.AssignProcessToJobObject.implementation = assign
    api.TerminateJobObject.implementation = lambda *_: events.append("terminate")
    resume_function = Function(resume)
    libraries = {"kernel32": api, "ntdll": SimpleNamespace(NtResumeProcess=resume_function)}
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_: libraries[name], raising=False)
    monkeypatch.setattr(helper, "sys", SimpleNamespace(platform="win32"))

    class ReadinessProcess:
        pid = 42
        returncode = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            assert self.returncode is not None

        def communicate(self, *, timeout):
            assert events == ["spawn", "assign", "resume", "child spawned"]
            self.returncode = 0
            return b"ready", None

        def poll(self):
            return self.returncode

        def kill(self):
            events.append("kill")
            self.returncode = 1

    def popen(args, *, creationflags, **kwargs):
        assert creationflags & 0x00000004  # CREATE_SUSPENDED
        events.append("spawn")
        return ReadinessProcess()

    monkeypatch.setattr(helper.subprocess, "Popen", popen)
    payload = SimpleNamespace(target="win32-x64", executable="readiness",
                              verify=lambda: None, namespace=lambda: "readiness-test")
    if failure is None:
        assert helper.run_cli(payload, {}, ["doctor"]) == (0, "ready", "")
        assert events == ["spawn", "assign", "resume", "child spawned", "terminate"]
    else:
        with pytest.raises(OSError):
            helper.run_cli(payload, {}, ["doctor"])
        expected = ["spawn", "assign"]
        if failure == "resume":
            expected.append("resume")
        assert events == expected + ["kill"]
    assert api.OpenProcess.calls == [(0x0901, False, 42)]
    assert sorted(call[0] for call in api.CloseHandle.calls) == [job_handle, process_handle]


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows native API")
def test_native_windows_resume_binding_is_available():
    resume = helper._windows_resume_function()
    assert resume.argtypes == [ctypes.wintypes.HANDLE]
    assert resume.restype is ctypes.c_long
