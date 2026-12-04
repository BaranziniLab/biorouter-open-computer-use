"""Windows API bindings preserve native handles and clean up on failure."""
import ctypes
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


def test_stop_closes_job_even_after_parent_exits():
    instance = helper.Helper(SimpleNamespace())
    instance.process = SimpleNamespace(poll=lambda: 0)
    job = SimpleNamespace(terminate=Function())
    instance._job = job
    instance.stop()
    assert len(job.terminate.calls) == 1
    assert instance._job is None
