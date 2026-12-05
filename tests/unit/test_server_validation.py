"""Malformed local protocol messages must not stop the reader or leak exceptions."""
import io
import json
import threading

import pytest

from opencomputeruseagent import DISPLAY_NAME
from opencomputeruseagent import consent
from opencomputeruseagent.server import ClientRequestError, Server


class Dispatcher:
    def __init__(self, ask, log):
        self.grants = type("Grants", (), {"can_ask": False})()
        self.entered = threading.Event()
        self.finish = threading.Event()
        self.calls = 0

    def startup(self):
        pass

    def shutdown(self):
        self.finish.set()

    def call(self, name, arguments, session, cancel):
        self.calls += 1
        self.entered.set()
        self.finish.wait(2)
        raise RuntimeError("secret diagnostic")


def messages(out):
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_invalid_envelopes_do_not_stop_reader():
    incoming = [
        [],
        {"jsonrpc": "2.0", "id": [], "method": "ping"},
        {"jsonrpc": "2.0", "id": 1, "method": []},
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": []},
        {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"capabilities": []}},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": []}},
        {"jsonrpc": "2.0", "id": {}, "result": {}},
        {"jsonrpc": "2.0", "id": 4, "method": "ping"},
    ]
    out = io.StringIO()
    server = Server(io.StringIO("\n".join(json.dumps(x) for x in incoming)), out, dispatcher_factory=Dispatcher)
    server.serve()
    answers = messages(out)
    assert answers[-1] == {"jsonrpc": "2.0", "id": 4, "result": {}}
    assert all(answer.get("error", {}).get("code") in (-32600, -32602) for answer in answers[:-1])


def test_duplicate_active_id_does_not_replace_cancel_or_start_another_call():
    out = io.StringIO()
    logs = []
    server = Server(io.StringIO(), out, dispatcher_factory=Dispatcher, log=logs.append)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_apps"}}
    server.handle(request)
    assert server.dispatcher.entered.wait(2)
    server.handle(request)
    assert server.dispatcher.calls == 1
    assert messages(out)[0]["error"]["code"] == -32600
    server.dispatcher.finish.set()
    for _ in range(100):
        if len(messages(out)) == 2:
            break
        threading.Event().wait(.01)
    assert messages(out)[1]["result"]["content"][0]["text"] == f"{DISPLAY_NAME} failed."
    assert logs == ["tool call failed"]
    assert "secret diagnostic" not in out.getvalue()


def test_elicitation_error_is_not_exposed():
    out = io.StringIO()
    server = Server(io.StringIO(), out, dispatcher_factory=Dispatcher)
    errors = []

    def ask():
        try:
            server.ask({}, timeout=2)
        except ClientRequestError as error:
            errors.append(str(error))

    thread = threading.Thread(target=ask)
    thread.start()
    for _ in range(100):
        if out.getvalue():
            break
        threading.Event().wait(.01)
    request_id = messages(out)[0]["id"]
    server.handle({"jsonrpc": "2.0", "id": request_id, "error": {"message": "secret diagnostic"}})
    thread.join(2)
    assert errors == ["The client could not show the consent question."]


def test_first_elicitation_response_declines_even_if_duplicate_accepts():
    class CardWriter(io.StringIO):
        def flush(self):
            request_id = messages(self)[0]["id"]
            server.handle({"jsonrpc": "2.0", "id": request_id, "result": {"action": "decline"}})
            server.handle({"jsonrpc": "2.0", "id": request_id, "result": {
                "action": "accept", "content": {"access": consent.LOOK_AND_ACT},
            }})

    server = Server(io.StringIO(), CardWriter(), dispatcher_factory=Dispatcher)
    grants = consent.Grants(server.ask, lambda: True, lambda: None)
    grants.can_ask = True
    with pytest.raises(consent.Refusal, match="did not allow"):
        grants.ensure("fixture-chat", consent.ACT)
    assert grants.level("fixture-chat") == 0


@pytest.mark.parametrize("arguments", [None, [], "text", 0, False])
def test_malformed_arguments_do_not_reach_admission_or_dispatch(arguments):
    class TrackingDispatcher(Dispatcher):
        def admit(self, name, session):
            pytest.fail("Malformed arguments reached admission")

        def call(self, name, arguments, session, cancel):
            pytest.fail("Malformed arguments reached dispatch")

    out = io.StringIO()
    server = Server(io.StringIO(), out, dispatcher_factory=TrackingDispatcher)
    server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                   "params": {"name": "fixture", "arguments": arguments}})
    result = messages(out)[0]["result"]
    assert result["isError"] and result["content"][0]["text"] == "arguments must be an object"
    assert not server._calls


@pytest.mark.parametrize("fields, expected", [({}, {}), ({"arguments": {"sample": 1}}, {"sample": 1})])
def test_omitted_arguments_default_to_an_object_and_objects_are_preserved(fields, expected):
    class RecordingDispatcher(Dispatcher):
        def call(self, name, arguments, session, cancel):
            self.arguments = arguments
            self.entered.set()
            return {}

    server = Server(io.StringIO(), io.StringIO(), dispatcher_factory=RecordingDispatcher)
    server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "fixture", **fields}})
    assert server.dispatcher.entered.wait(2)
    assert server.dispatcher.arguments == expected


def test_invalid_json_and_surrogate_do_not_stop_reader():
    incoming = ('{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n'
                + '[' * 1100 + '0' + ']' * 1100 + '\n'
                + '{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n')
    out = io.StringIO()
    server = Server(io.StringIO(incoming), out, dispatcher_factory=Dispatcher)
    server.serve()
    answers = messages(out)
    assert answers[0]["error"]["code"] == -32700
    assert answers[1]["error"]["code"] in (-32700, -32600)
    assert answers[2]["id"] == "\ud800"
    assert "\\ud800" in out.getvalue()
