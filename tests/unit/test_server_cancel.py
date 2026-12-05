"""The server's handling of a cancel, with a stand-in dispatcher (no helper, no threads racing)."""
import io
import json
import threading

import pytest

from opencomputeruseagent.server import Server


class LateCancelDispatcher:
    """A call that finishes, but whose cancel lands before the server could answer it."""

    def __init__(self, ask, log):
        self.ended, self.admitted = [], []
        self.grants = type("G", (), {"can_ask": False})()
        self.done = threading.Event()

    def startup(self):
        pass

    def shutdown(self):
        pass

    def admit(self, name, session):
        self.admitted.append((name, session))
        return "ticket"

    def call(self, name, arguments, session, cancel, ticket=None):
        assert ticket == "ticket"
        cancel.set()  # the cancel arrives just after the helper answered
        return {"content": [{"type": "text", "text": "late"}]}

    def cancelled(self, session):
        self.ended.append(session)
        self.done.set()


def test_a_late_cancel_drops_the_result_and_ends_the_chats_access():
    out = io.StringIO()
    server = Server(io.StringIO(), out, dispatcher_factory=LateCancelDispatcher)
    server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                   "params": {"name": "click", "arguments": {}, "_meta": {"biorouter-session-id": "chat-9"}}})
    assert server.dispatcher.done.wait(5)
    assert server.dispatcher.admitted == [("click", "chat-9")]
    assert server.dispatcher.ended == ["chat-9"]
    assert "late" not in out.getvalue()


def test_calls_are_admitted_in_the_order_they_arrive():
    out = io.StringIO()
    server = Server(io.StringIO(), out, dispatcher_factory=LateCancelDispatcher)
    for request_id, name in ((1, "click"), (2, "type_text"), (3, "press_key")):
        server.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                       "params": {"name": name, "_meta": {"biorouter-session-id": "c"}}})
    assert [name for name, _ in server.dispatcher.admitted] == ["click", "type_text", "press_key"]
    json.dumps(server.dispatcher.admitted)


def test_a_call_whose_params_are_not_an_object_is_answered_and_the_reader_survives():
    out = io.StringIO()
    server = Server(io.StringIO(), out, dispatcher_factory=LateCancelDispatcher)
    server.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": [1, 2]})
    deadline = threading.Event()
    for _ in range(50):
        if out.getvalue():
            break
        deadline.wait(0.05)
    answer = json.loads(out.getvalue().splitlines()[0])
    assert answer["id"] == 5 and answer["result"]["isError"] is True
    server.handle({"jsonrpc": "2.0", "id": 6, "method": "ping"})
    assert '"id":6' in out.getvalue()


class WriterBarrier:
    def __init__(self):
        self.lock = threading.Lock()
        self.waiting = threading.Event()
        self.thread = None

    def __enter__(self):
        self.thread = threading.current_thread()
        self.waiting.set()
        self.lock.acquire()

    def __exit__(self, *_):
        self.lock.release()


class FixtureDispatcher(LateCancelDispatcher):
    def __init__(self, ask, log):
        super().__init__(ask, log)
        self.teardown_started = threading.Event()
        self.allow_teardown = threading.Event()
        self.released = []

    def call(self, name, arguments, session, cancel, ticket=None):
        return {"content": [{"type": "text", "text": "fixture reply"}]}

    def cancelled(self, session):
        self.teardown_started.set()
        self.allow_teardown.wait(5)
        super().cancelled(session)

    def release(self, ticket):
        self.released.append(ticket)


def fixture_request(request_id):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": "fixture", "_meta": {"biorouter-session-id": "fixture-chat"}}}


def test_cancel_while_waiting_for_writer_drops_result_and_settles_access_before_readmission():
    out = io.StringIO()
    server = Server(io.StringIO(), out, dispatcher_factory=FixtureDispatcher)
    barrier = WriterBarrier()
    server._write_lock = barrier
    try:
        with barrier.lock:
            server.handle(fixture_request(7))
            assert barrier.waiting.wait(5)
            worker = barrier.thread
            assert 7 in server._calls
            server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
        assert server.dispatcher.teardown_started.wait(5)
        assert 7 in server._calls
        assert server.dispatcher.released == []
        server.handle(fixture_request(7))
        assert json.loads(out.getvalue().splitlines()[0])["error"]["code"] == -32600
        server.handle(fixture_request(8))
        assert json.loads(out.getvalue().splitlines()[1])["result"]["isError"]
        assert server.dispatcher.admitted == [("fixture", "fixture-chat")]
    finally:
        server.dispatcher.allow_teardown.set()
    worker.join(5)
    assert not worker.is_alive()
    assert "fixture reply" not in out.getvalue()
    assert 7 not in server._calls
    assert server.dispatcher.ended == ["fixture-chat"]
    assert server.dispatcher.released == ["ticket"]
    barrier.waiting.clear()
    server.handle(fixture_request(7))
    assert barrier.waiting.wait(5)
    barrier.thread.join(5)
    assert json.loads(out.getvalue().splitlines()[2])["id"] == 7


@pytest.mark.parametrize("stage", ["write", "flush"])
def test_failed_response_ends_access_and_releases_active_request(stage):
    class BrokenWriter(io.StringIO):
        def write(self, line):
            if stage == "write":
                raise BrokenPipeError("fixture diagnostic")
            return super().write(line)

        def flush(self):
            raise BrokenPipeError("fixture diagnostic")

    logs = []
    server = Server(io.StringIO(), BrokenWriter(), dispatcher_factory=FixtureDispatcher, log=logs.append)
    barrier = WriterBarrier()
    server._write_lock = barrier
    server.dispatcher.allow_teardown.set()
    server.handle(fixture_request(7))
    assert barrier.waiting.wait(5)
    barrier.thread.join(5)
    assert not barrier.thread.is_alive()
    assert server.dispatcher.ended == ["fixture-chat"]
    assert server.dispatcher.released == ["ticket"]
    assert not server._calls
    assert logs == ["tool response failed"]


def test_blocked_response_does_not_block_cancel_for_another_request():
    class BlockingWriter(io.StringIO):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, line):
            self.entered.set()
            assert self.release.wait(2)
            return super().write(line)

    out = BlockingWriter()
    server = Server(io.StringIO(), out, dispatcher_factory=FixtureDispatcher)
    server.dispatcher.allow_teardown.set()
    server.handle(fixture_request(7))
    assert out.entered.wait(2)
    server.handle(fixture_request(8))
    second_cancel = server._calls[8][0]
    finished = threading.Event()

    def cancel_second():
        server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 8}})
        finished.set()

    cancellation = threading.Thread(target=cancel_second, daemon=True)
    cancellation.start()
    try:
        assert finished.wait(2)
        assert second_cancel.is_set()
    finally:
        out.release.set()
    cancellation.join(2)
    assert not cancellation.is_alive()
    assert server.dispatcher.done.wait(2)
    assert server.dispatcher.ended == ["fixture-chat"]
    assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == [7]


def test_cancel_after_response_commit_keeps_request_reserved_until_write_finishes():
    class BlockingWriter(io.StringIO):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def write(self, line):
            self.entered.set()
            assert self.release.wait(2)
            return super().write(line)

    out = BlockingWriter()
    server = Server(io.StringIO(), out, dispatcher_factory=FixtureDispatcher)
    server.handle(fixture_request(7))
    assert out.entered.wait(2)
    cancel = server._calls[7][0]
    try:
        server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
        assert not cancel.is_set()
        assert 7 in server._calls
        assert server.dispatcher.released == []
    finally:
        out.release.set()
    for _ in range(40):
        with server._calls_lock:
            if 7 not in server._calls:
                break
        threading.Event().wait(0.05)
    assert 7 not in server._calls
    assert server.dispatcher.released == ["ticket"]
    assert server.dispatcher.ended == []
    assert json.loads(out.getvalue().splitlines()[0])["id"] == 7
