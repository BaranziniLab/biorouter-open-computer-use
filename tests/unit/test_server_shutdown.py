"""Server shutdown retains ownership until its dispatcher confirms teardown."""
import io
import signal
import threading

from opencomputeruseagent import server as server_module
from opencomputeruseagent.server import Server


class RetryingDispatcher:
    def __init__(self, ask, log):
        self.attempts = 0
        self.owner_held = True

    def startup(self):
        pass

    def shutdown(self):
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("unconfirmed helper teardown")
        self.owner_held = False


def test_eof_retries_teardown_before_return(monkeypatch):
    output = io.StringIO()
    logs = []
    sleeps = []
    server = Server(io.StringIO(), output, dispatcher_factory=RetryingDispatcher, log=logs.append)
    pending = threading.Event()
    server._calls[1] = (pending, "session")
    server._active_cancels[1] = pending

    def wait_for_retry(seconds):
        assert server.dispatcher.owner_held
        assert pending.is_set()
        sleeps.append(seconds)

    monkeypatch.setattr(server_module.time, "sleep", wait_for_retry)
    assert server.serve() == 0
    assert server.dispatcher.attempts == 2
    assert sleeps == [1]
    assert logs == ["helper shutdown failed; retrying"]
    assert not server.dispatcher.owner_held
    server.shutdown()
    assert server.dispatcher.attempts == 2


def test_signal_during_event_set_never_reenters_shutdown(monkeypatch):
    handlers = {}
    exited = threading.Event()
    exit_calls = []
    cancellation = threading.Event()
    real_set = cancellation.set
    shutdown_started = threading.Event()
    shutdown_release = threading.Event()
    dispatcher_calls = []
    sockets = []
    create_socketpair = server_module.socket.socketpair

    def socketpair():
        pair = create_socketpair()
        sockets.extend(pair)
        return pair

    class Streams:
        def fileno(self):
            return 0

    class SignalServer:
        def __init__(self, reader, writer, log):
            pass

        def shutdown(self):
            assert sockets[1].getblocking() is False
            dispatcher_calls.append("started")
            cancellation.set()
            shutdown_started.set()
            assert shutdown_release.wait(2)
            dispatcher_calls.append("confirmed")

        def serve(self):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            assert shutdown_started.wait(2)
            assert not exited.is_set()
            shutdown_release.set()
            assert exited.wait(2)
            return 0

    def signal_during_set():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        real_set()

    def record_exit(code):
        exit_calls.append(code)
        exited.set()

    monkeypatch.setattr(cancellation, "set", signal_during_set)
    monkeypatch.setattr(server_module.sys, "stdin", Streams())
    monkeypatch.setattr(server_module.sys, "stdout", Streams())
    monkeypatch.setattr(server_module, "open", lambda *args, **kwargs: io.StringIO(), raising=False)
    monkeypatch.setattr(server_module, "Server", SignalServer)
    monkeypatch.setattr(server_module.socket, "socketpair", socketpair)
    monkeypatch.setattr(signal, "signal", lambda name, handler: handlers.__setitem__(name, handler))
    monkeypatch.setattr(server_module.os, "_exit", record_exit)

    assert server_module.run_stdio() == 0
    assert cancellation.is_set()
    assert dispatcher_calls == ["started", "confirmed"]
    assert exit_calls == [0]


def test_eof_waits_for_concurrent_signal_cleanup():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class BlockingDispatcher(RetryingDispatcher):
        def shutdown(self):
            self.attempts += 1
            started.set()
            assert release.wait(2)
            self.owner_held = False

    server = Server(io.StringIO(), io.StringIO(), dispatcher_factory=BlockingDispatcher)
    worker = threading.Thread(target=server.shutdown, daemon=True)
    worker.start()
    assert started.wait(2)

    def serve():
        server.serve()
        finished.set()

    reader = threading.Thread(target=serve, daemon=True)
    reader.start()
    assert not finished.wait(0.05)
    assert server.dispatcher.owner_held
    release.set()
    assert finished.wait(2)
    worker.join(2)
    assert not worker.is_alive()
    assert server.dispatcher.attempts == 1
    assert not server.dispatcher.owner_held


def test_shutdown_cancels_and_stops_helper_while_stdout_lock_is_blocked():
    server = Server(io.StringIO(), io.StringIO(), dispatcher_factory=RetryingDispatcher)
    server.dispatcher.attempts = 1
    pending = threading.Event()
    server._calls[1] = (pending, "session")
    server._active_cancels[1] = pending
    finished = threading.Event()

    def shutdown():
        server.shutdown()
        finished.set()

    with server._calls_lock:
        worker = threading.Thread(target=shutdown, daemon=True)
        worker.start()
        assert finished.wait(2)
        assert pending.is_set()
        assert not server.dispatcher.owner_held
    worker.join(2)
    assert not worker.is_alive()
