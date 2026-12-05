"""Server shutdown retains ownership until its dispatcher confirms teardown."""
import io
import signal
import threading

from opencomputeruseagent import server as server_module
from opencomputeruseagent.server import Server


class RetryingDispatcher:
    def __init__(self, ask, log):
        self.attempts = 0
        self.server = None
        self.owner_held = True
        self.reentrant_result = None

    def startup(self):
        pass

    def shutdown(self):
        self.attempts += 1
        if self.attempts == 1:
            self.reentrant_result = self.server.shutdown()
            raise RuntimeError("unconfirmed helper teardown")
        self.owner_held = False


def test_eof_retries_teardown_before_return_and_ignores_reentrant_shutdown(monkeypatch):
    output = io.StringIO()
    logs = []
    sleeps = []
    server = Server(io.StringIO(), output, dispatcher_factory=RetryingDispatcher, log=logs.append)
    server.dispatcher.server = server
    pending = threading.Event()
    server._calls[1] = (pending, "session")

    def wait_for_retry(seconds):
        assert server.dispatcher.owner_held
        assert pending.is_set()
        sleeps.append(seconds)

    monkeypatch.setattr(server_module.time, "sleep", wait_for_retry)
    assert server.serve() == 0
    assert server.dispatcher.attempts == 2
    assert server.dispatcher.reentrant_result is False
    assert sleeps == [1]
    assert logs == ["helper shutdown failed; retrying"]
    assert not server.dispatcher.owner_held
    assert server.shutdown() is True
    assert server.dispatcher.attempts == 2


def test_repeated_signal_waits_for_the_in_progress_shutdown(monkeypatch):
    handlers = {}
    exit_calls = []
    dispatcher_calls = []

    class Streams:
        def fileno(self):
            return 0

    class SignalServer:
        def __init__(self, reader, writer, log):
            self.shutting_down = False

        def shutdown(self):
            if self.shutting_down:
                return False
            self.shutting_down = True
            dispatcher_calls.append("started")
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            assert not exit_calls
            dispatcher_calls.append("confirmed")
            return True

        def serve(self):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return 0

    monkeypatch.setattr(server_module.sys, "stdin", Streams())
    monkeypatch.setattr(server_module.sys, "stdout", Streams())
    monkeypatch.setattr(server_module, "open", lambda *args, **kwargs: io.StringIO(), raising=False)
    monkeypatch.setattr(server_module, "Server", SignalServer)
    monkeypatch.setattr(signal, "signal", lambda name, handler: handlers.__setitem__(name, handler))
    monkeypatch.setattr(server_module.os, "_exit", exit_calls.append)

    assert server_module.run_stdio() == 0
    assert dispatcher_calls == ["started", "confirmed"]
    assert exit_calls == [0]
