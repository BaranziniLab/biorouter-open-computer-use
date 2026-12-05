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
             "AssignProcessToJobObject", "TerminateJobObject", "QueryInformationJobObject")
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


@pytest.mark.parametrize("failed_call", ["SetInformationJobObject", "AssignProcessToJobObject"])
def test_job_failure_closes_all_acquired_handles(monkeypatch, failed_call):
    api = kernel()
    job_handle, process_handle = 0x123456789, 0x23456789a
    api.CreateJobObjectW.implementation = lambda *args: job_handle
    getattr(api, failed_call).implementation = lambda *args: 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: api, raising=False)
    with pytest.raises(OSError):
        helper._WindowsJob(SimpleNamespace(_handle=process_handle))
    assert api.CloseHandle.calls == [(job_handle,)]
    expected_assignment = [(job_handle, process_handle)] if failed_call == "AssignProcessToJobObject" else []
    assert api.AssignProcessToJobObject.calls == expected_assignment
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


@pytest.mark.parametrize("failure", ["terminate", "query", "active", "close"])
def test_stop_retains_an_unconfirmed_job_until_it_can_be_verified(monkeypatch, failure):
    api = kernel()
    job_handle, process_handle = 0x123456789, 0x23456789a
    api.CreateJobObjectW.implementation = lambda *_: job_handle
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: api, raising=False)
    monkeypatch.setattr(helper, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(helper.time, "monotonic", Function(iter((0, 3)).__next__))
    monkeypatch.setattr(helper.time, "sleep", lambda _: None)
    instance = helper.Helper(SimpleNamespace())
    instance.process = SimpleNamespace(_handle=process_handle, poll=lambda: 0)
    job = instance._job = helper._WindowsJob(instance.process)
    api.TerminateJobObject.implementation = lambda *_: failure != "terminate"
    api.CloseHandle.implementation = lambda *_: failure != "close"

    def query(handle, info_class, buf, size, returned):
        assert handle == job_handle and info_class == 1
        assert size == ctypes.sizeof(buf._obj)
        buf._obj.ActiveProcesses = 1 if failure == "active" else 0
        return failure != "query"

    api.QueryInformationJobObject.implementation = query
    with pytest.raises(OSError):
        instance.stop()
    assert instance._job is job and job.handle == job_handle
    assert instance.process is not None
    assert bool(api.CloseHandle.calls) == (failure == "close")

    api.TerminateJobObject.implementation = lambda *_: 1
    api.CloseHandle.implementation = lambda *_: 1
    failure = None
    monkeypatch.setattr(helper.time, "monotonic", lambda: 0)
    instance.stop()
    assert instance._job is None and instance.process is None and job.handle is None


@pytest.mark.parametrize("failure", [None, "assign", "resume"])
def test_readiness_is_suspended_until_assigned_to_its_job(monkeypatch, failure):
    events = []
    api = kernel()
    job_handle, process_handle = 0x123456789, 0x23456789a
    api.CreateJobObjectW.implementation = lambda *_: job_handle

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

    def terminate(*_):
        events.append("terminate")
        return 1

    api.AssignProcessToJobObject.implementation = assign
    api.TerminateJobObject.implementation = terminate
    resume_function = Function(resume)
    libraries = {"kernel32": api, "ntdll": SimpleNamespace(NtResumeProcess=resume_function)}
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_: libraries[name], raising=False)
    monkeypatch.setattr(helper, "sys", SimpleNamespace(platform="win32"))

    class ReadinessProcess:
        _handle = process_handle
        returncode = None
        stdout = SimpleNamespace(close=Function())

        def communicate(self, *, timeout):
            assert events == ["spawn", "assign", "resume", "child spawned"]
            self.returncode = 0
            return b"ready", None

        def poll(self):
            return self.returncode

        def kill(self):
            events.append("kill")
            self.returncode = 1

        def wait(self, *, timeout):
            if self.returncode is None:
                self.returncode = 1
            return self.returncode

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
        assert events == expected + ["terminate" if failure == "resume" else "kill"]
    assert api.CloseHandle.calls == [(job_handle,)]


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows native API")
def test_native_windows_resume_binding_is_available():
    resume = helper._windows_resume_function()
    assert resume.argtypes == [ctypes.wintypes.HANDLE]
    assert resume.restype is ctypes.c_long
