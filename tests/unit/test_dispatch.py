import json
import threading
import time

import pytest

from conftest import SESSION_ENV, needs_posix, write_payload
from opencomputeruseagent import DISPLAY_NAME, consent, dispatch, framing, guard, host
from opencomputeruseagent.desktop_lock import DesktopLock
from opencomputeruseagent.dispatch import CANCELLED_CALL, OVERLAP_REFUSAL, Dispatcher

pytestmark = needs_posix

ALLOW = {"action": "accept", "content": {"access": consent.LOOK_AND_ACT}}
LOOK_ONLY = {"action": "accept", "content": {"access": consent.LOOK_ONLY}}


class StaticIdentity:
    def __init__(self, own_pids=()):
        self.identity = guard.Identity(pids=own_pids)

    def get(self):
        return self.identity


class Rig:
    def __init__(self, tmp_path, answers=(ALLOW,), own_pids=(), question=None, **env):
        write_payload(tmp_path)
        self.answers = list(answers)
        self.cards = []
        environ = dict(SESSION_ENV, HOME=str(tmp_path), **env)
        self.lock = DesktopLock(tmp_path / "lock" / "computer-use.desktop.lock")
        self.d = Dispatcher(ask=self.ask, environ=environ, root=tmp_path, lock=self.lock, target="linux-x64",
                            identity=StaticIdentity(own_pids), question_refusal=lambda: question)
        self.d.grants.can_ask = True

    def ask(self, params, cancel):
        self.cards.append(params)
        return self.answers.pop(0) if self.answers else {"action": "decline"}

    def call(self, name, arguments=None, session="chat-1", cancel=None, ticket=None):
        return self.d.call(name, arguments or {}, session, cancel, ticket=ticket)

    def close(self):
        self.d.shutdown()


@pytest.fixture
def rig(tmp_path, pass_fake_variables, monkeypatch):
    monkeypatch.setattr(dispatch, "linux_checks", lambda *args: {
        "missing_session_variables": [], "missing_packages": [],
    })
    monkeypatch.setattr(dispatch, "run_cli", lambda *args, **kwargs: (0, '{"state":"ready"}', ""))
    monkeypatch.setattr(host, "macos_executable",
                        lambda pid: "/Applications/Editor.app/Contents/MacOS/Editor" if pid in (42, 4242) else None)
    made = []

    def make(**kwargs):
        made.append(Rig(tmp_path, **kwargs))
        return made[-1]

    yield make
    for r in made:
        r.close()


def text(result):
    return "\n".join(b["text"] for b in result["content"] if b["type"] == "text")


def test_one_card_then_look_and_act(rig):
    r = rig()
    state = r.call("get_app_state", {"app": "Editor"})
    assert not state.get("isError"), text(state)
    assert text(state).startswith('[Content read from the app "Editor"')
    assert not any(b["type"] == "image" for b in state["content"])
    clicked = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"})
    assert not clicked.get("isError"), text(clicked)
    assert len(r.cards) == 1 and r.lock.held


@pytest.mark.parametrize("name,arguments,receiving_window", [
    ("click", {"x": 5000, "y": 10}, "off-window prompt"),
    ("click", {"element_index": "0"}, "overlapping prompt"),
    ("click", {"element_index": "0", "click_method": "auto"}, "overlapping prompt"),
    ("click", {"element_index": "0", "click_method": "global"}, "overlapping prompt"),
    ("click", {"element_index": "0", "click_method": "accessibility", "x": 1, "y": 1}, "overlapping prompt"),
    ("drag", {"from_x": 1, "from_y": 1, "to_x": 3, "to_y": 3}, "overlapping prompt"),
])
def test_linux_pointer_paths_never_reach_the_receiving_window(rig, monkeypatch, name, arguments, receiving_window):
    r = rig()
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    received = []

    def desktop_input(*args, **kwargs):
        received.append(receiving_window)
        return framing.text_result("ok")

    monkeypatch.setattr(r.d.helper, "call_tool", desktop_input)
    result = r.call(name, dict(arguments, app="Editor"))
    assert result["isError"] and text(result) == dispatch.LINUX_POINTER_REFUSAL
    assert received == []


def test_acting_needs_a_fresh_look_in_this_chat(rig):
    r = rig()
    refused = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"})
    assert refused["isError"] and "Run get_app_state" in text(refused)


def test_a_failed_action_needs_a_new_look(rig):
    r = rig(FAKE_FAIL="click")
    r.call("get_app_state", {"app": "Editor"})
    failed = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"})
    assert failed["isError"]
    again = r.call("type_text", {"app": "Editor", "text": "hello"})
    assert again["isError"] and "Run get_app_state" in text(again)


def test_unidentified_state_withholds_content_and_invalidates_an_old_observation(rig, monkeypatch):
    r = rig()
    app = {"app": "Editor"}
    assert not r.call("get_app_state", app).get("isError")
    monkeypatch.setattr(r.d.helper, "call_tool", lambda *args, **kwargs: framing.text_result("unidentified content"))
    result = r.call("get_app_state", app)
    assert result["isError"] and "unidentified content" not in text(result)
    assert "Run get_app_state" in text(r.call("click", dict(app, element_index="0", click_method="accessibility")))


def test_action_acknowledgement_still_requires_a_fresh_observation(rig, monkeypatch):
    r = rig()
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    monkeypatch.setattr(r.d.helper, "call_tool", lambda *args, **kwargs: framing.text_result("ok"))
    args = {"app": "Editor", "element_index": "0", "click_method": "accessibility"}
    result = r.call("click", args)
    assert not result.get("isError") and "The action completed" in text(result)
    assert r.call("click", args)["isError"]


def test_biorouters_own_window_is_withheld(rig):
    r = rig(own_pids=(4242,))
    result = r.call("get_app_state", {"app": "Editor"})
    assert result["isError"] and "Biorouter itself" in text(result)
    assert "App=Editor" not in json.dumps(result)


def test_macos_state_withholds_localized_protected_owner_without_bundle_id(rig, monkeypatch):
    r = rig()
    r.d.target = "darwin-arm64"
    monkeypatch.setattr(host, "macos_executable",
                        lambda pid: "/System/Library/CoreServices/SecurityAgent.app/Contents/MacOS/SecurityAgent")
    result = r.call("get_app_state", {"app": "Authentification"})
    assert result["isError"] and text(result) == guard.SECURITY_PROMPT_REFUSAL
    assert all(block["type"] != "image" for block in result["content"])
    assert r.d.observed == {}


def test_macos_state_withholds_content_when_owner_is_unknown(rig, monkeypatch):
    r = rig()
    r.d.target = "darwin-arm64"
    monkeypatch.setattr(host, "macos_executable", lambda pid: None)
    result = r.call("get_app_state", {"app": "Editor"})
    assert result["isError"] and text(result) == dispatch.STATE_IDENTITY_REFUSAL
    assert all(block["type"] != "image" for block in result["content"])
    assert r.d.observed == {}


@pytest.mark.parametrize("replacement", [None, "/Applications/Other.app/Contents/MacOS/Other"])
def test_macos_action_discards_observation_when_owner_changes_or_disappears(rig, monkeypatch, replacement):
    r = rig()
    r.d.target = "darwin-arm64"
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    monkeypatch.setattr(host, "macos_executable", lambda pid: replacement)

    def unexpected_call(*args, **kwargs):
        pytest.fail("action reached the helper after its observed owner could no longer be verified")

    monkeypatch.setattr(r.d.helper, "call_tool", unexpected_call)
    result = r.call("click", {"app": "Editor", "element_index": "0"})
    assert result["isError"] and text(result) == dispatch.STALE_REFUSAL
    assert "Editor" not in r.d.observed["chat-1"]


def test_macos_action_withholds_returned_state_when_owner_changes_during_call(rig, monkeypatch):
    r = rig()
    r.d.target = "darwin-arm64"
    original = "/Applications/Editor.app/Contents/MacOS/Editor"
    path = iter((original, original, "/Applications/Other.app/Contents/MacOS/Other"))
    monkeypatch.setattr(host, "macos_executable", lambda pid: next(path))
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    result = r.call("click", {"app": "Editor", "element_index": "0"})
    assert result["isError"] and text(result) == dispatch.STATE_IDENTITY_REFUSAL
    assert all(block["type"] != "image" for block in result["content"])
    assert "Editor" not in r.d.observed["chat-1"]


def test_naming_biorouter_is_refused_before_any_card(rig):
    r = rig()
    for app in ("Biorouter", "com.electron.biorouter", "Open Computer Use Agent"):
        result = r.call("get_app_state", {"app": app})
        assert result["isError"] and "Biorouter itself" in text(result)
    result = r.call("get_app_state", {"app": "SecurityAgent"})
    assert "security or password prompt" in text(result)
    assert r.cards == []


def test_list_apps_leaves_out_biorouter_and_prompts(rig):
    r = rig(own_pids=(7,), FAKE_LIST="Other Chat -- Other Chat [running, pid=7, window=Private]|"
            "gedit -- gedit [running, pid=8, window=Doc]|"
            "Keychain Access -- Keychain Access [running, pid=9, window=Unlock]|Unrecognized output")
    listed = text(r.call("list_apps"))
    assert "gedit" in listed and "Other Chat" not in listed
    assert "Keychain Access" not in listed and "Unrecognized output" not in listed


def test_list_apps_never_parses_lines_inside_a_private_key_block(rig):
    label = "PRIVATE KEY"
    r = rig(FAKE_LIST="-----BEGIN " + label + "-----|"
            "fixture-private-body -- fixture-private-body [running, pid=8, window=Doc]|"
            "-----END " + label + "-----")
    listed = text(r.call("list_apps"))
    assert "fixture-private-body" not in listed


def test_list_apps_withholds_a_private_key_split_across_list_blocks(rig):
    r = rig()
    result = {"content": [
        {"type": "text", "text": "-----BE"},
        {"type": "text", "text": "GIN PRIVATE KEY-----"},
        {"type": "text", "text": "Fixture body -- Editor [running, pid=8, window=Doc]"},
    ]}
    assert text(r.d._filter_list(result)) == "No apps available to list."


def test_display_capture_is_refused_and_window_capture_checked(rig):
    r = rig(own_pids=(7,))
    assert "Whole display capture" in text(r.call("screen_capture", {}))
    assert "Whole display capture" in text(r.call("screen_capture", {"display": 0}))
    r.d.target = "darwin-arm64"
    ok = r.call("screen_capture", {"window_title": "Doc"})
    assert not ok.get("isError") and any(b["type"] == "image" for b in ok["content"])


def test_capture_of_an_own_window_is_refused(rig):
    r = rig(own_pids=(7,), FAKE_CAPTURE_TARGET='{"id": 1, "title": "Biorouter", "app": "Biorouter", "pid": 7}')
    r.d.target = "darwin-arm64"
    refused = r.call("screen_capture", {"window_title": "Biorouter"})
    assert refused["isError"] and "Biorouter itself" in text(refused)


def test_capture_and_listing_refuse_localized_security_app(rig, monkeypatch):
    r = rig(FAKE_CAPTURE_TARGET='{"id": 1, "title": "Prompt", "app": "Authentification", "pid": 42}')
    r.d.target = "darwin-arm64"
    monkeypatch.setattr(host, "macos_executable",
                        lambda pid: "/System/Library/CoreServices/SecurityAgent.app/Contents/MacOS/SecurityAgent")
    refused = r.call("screen_capture", {"window_title": "Prompt"})
    assert refused["isError"] and text(refused) == guard.SECURITY_PROMPT_REFUSAL
    assert all(block["type"] != "image" for block in refused["content"])
    listed = r.call("screen_capture", {"list_only": True})
    assert "Authentification" not in text(listed)


@pytest.mark.parametrize("captured_owner", [None, "/Applications/Other.app/Contents/MacOS/Other"])
def test_capture_withholds_pixels_when_captured_owner_changes_or_cannot_be_identified(rig, monkeypatch, captured_owner):
    r = rig()
    r.d.target = "darwin-arm64"
    owners = iter(["/Applications/Editor.app/Contents/MacOS/Editor", captured_owner])
    monkeypatch.setattr(host, "macos_executable", lambda pid: next(owners))
    result = r.call("screen_capture", {"window_title": "Doc"})
    assert result["isError"] and text(result) == dispatch.CAPTURE_REFUSAL
    assert all(block["type"] != "image" for block in result["content"])


@pytest.mark.parametrize("target", ["linux-x64", "win32-x64"])
def test_composited_window_capture_is_refused_before_asking(rig, target):
    r = rig()
    r.d.target = target
    result = r.call("screen_capture", {"window_title": "Doc"})
    assert result["isError"] and "can include other apps" in text(result)
    assert r.cards == [] and r.d.helper is None


@pytest.mark.parametrize("actual", [{}, {"app": "Biorouter", "pid": 7, "id": 3},
                                   {"app": "Editor", "pid": 42, "id": 4}])
def test_capture_rechecks_identity_before_returning_pixels(rig, actual):
    r = rig()
    r.d.target = "darwin-arm64"
    answers = iter([
        framing.text_result(json.dumps({"target": {"app": "Editor", "pid": 42, "id": 3}})),
        {"content": [{"type": "text", "text": json.dumps({"target": actual})},
                     {"type": "image", "data": "fixture image"}]},
    ])
    r.d._helper_for = lambda session: type("Helper", (), {"call_tool": lambda *a, **kw: next(answers)})()
    result = r.call("screen_capture", {"window_title": "Doc"})
    assert result["isError"] and all(block["type"] != "image" for block in result["content"])


def test_topology_listing_drops_own_windows(rig):
    r = rig(own_pids=(7,), FAKE_CAPTURE_TARGET='{"title": "Chat", "app": "Biorouter", "pid": 7}')
    listed = text(r.call("screen_capture", {"list_only": True}))
    assert '"pid": 7' not in listed


def test_title_listing_drops_unidentified_windows(rig):
    r = rig(FAKE_CAPTURE_TARGET='{"title": "Unidentified window", "index": 0}')
    listed = text(r.call("screen_capture", {"list_only": True, "window_title": "Window"}))
    assert "Unidentified window" not in listed and '"target"' not in listed


@pytest.mark.parametrize("list_only", [True, False])
def test_capture_metadata_redacts_private_key_before_serializing(rig, list_only):
    label = "PRIVATE KEY"
    title = "Doc\n-----BEGIN " + label + "-----\nfixture-private-body\n-----END " + label + "-----"
    r = rig(FAKE_CAPTURE_TARGET=json.dumps({"id": 1, "title": title, "app": "Editor", "pid": 4242}))
    r.d.target = "darwin-arm64"
    result = r.call("screen_capture", {"window_title": "Doc", "list_only": list_only})
    output = text(result)
    assert not result.get("isError")
    assert "[redacted secret]" in output and "fixture-private-body" not in output
    assert json.loads(output.split("\n", 1)[1])["target"]["title"] == "Doc\n[redacted secret]"


def test_helper_password_error_keeps_only_the_refusal_code(rig, monkeypatch):
    r = rig()
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    monkeypatch.setattr(r.d.helper, "call_tool",
                        lambda *a, **kw: framing.error_result("password_field: private details"))
    result = r.call("type_text", {"app": "Editor", "text": "example"})
    assert result["isError"] and text(result) == "password_field: Ask the person to enter their password."


def test_terminals_are_look_and_click_only(rig):
    r = rig()
    r.call("get_app_state", {"app": "Terminal"})
    assert not r.call("click", {"app": "Terminal", "element_index": "0", "click_method": "accessibility"}).get("isError")
    r.call("get_app_state", {"app": "Terminal"})
    for name, args in (("type_text", {"text": "ls"}), ("press_key", {"key": "Return"}),
                       ("set_value", {"element_index": "0", "value": "x"})):
        refused = r.call(name, dict(args, app="Terminal"))
        assert refused["isError"] and "terminal" in text(refused)


def test_privacy_settings_are_look_only(rig):
    r = rig(FAKE_TITLE="Privacy & Security")
    looked = r.call("get_app_state", {"app": "System Settings"})
    assert not looked.get("isError")
    refused = r.call("click", {"app": "System Settings", "element_index": "0", "click_method": "accessibility"})
    assert refused["isError"] and "never changes it" in text(refused)


def test_secrets_and_clipboard_chords_are_refused_before_asking(rig):
    r = rig()
    assert "looks like a secret" in text(r.call("type_text", {"app": "Editor", "text": "ghp_" + "a" * 36}))
    assert "looks like a secret" in text(r.call("set_value", {"app": "Editor", "element_index": "1",
                                                              "value": "AKIAABCDEFGHIJKLMNOP"}))
    assert "Copy, cut and paste" in text(r.call("press_key", {"app": "Editor", "key": "ctrl+v"}))
    assert r.cards == []


def test_look_only_grant_refuses_an_action_after_the_upgrade_is_declined(rig):
    r = rig(answers=(LOOK_ONLY, {"action": "decline"}))
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    refused = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"})
    assert refused["isError"] and "only to look" in text(refused)
    assert len(r.cards) == 2


def test_invalid_arguments_are_refused_before_asking(rig):
    r = rig()
    result = r.call("click", {"app": "Editor", "click_count": 0})
    assert result["isError"] and "Invalid arguments" in text(result)
    assert r.cards == []


def test_browser_sessions_are_refused(rig):
    r = rig(BIOROUTER_SERVE_UI="/usr/share/biorouter/web")
    result = r.call("get_app_state", {"app": "Editor"})
    assert "biorouter serve" in text(result) and r.cards == []


def test_a_missing_desktop_session_is_refused(tmp_path, pass_fake_variables):
    write_payload(tmp_path)
    d = Dispatcher(ask=lambda p, c: ALLOW, environ={"HOME": str(tmp_path)}, root=tmp_path,
                   lock=DesktopLock(tmp_path / "l"), target="linux-x64", identity=StaticIdentity(),
                   question_refusal=lambda: None)
    d.grants.can_ask = True
    result = d.call("get_app_state", {"app": "Editor"}, "c")
    assert "XDG_RUNTIME_DIR" in text(result)


def test_unsupported_computers_get_a_plain_answer(tmp_path):
    d = Dispatcher(environ={}, root=tmp_path, lock=DesktopLock(tmp_path / "l"), target=None, identity=StaticIdentity(),
                   question_refusal=lambda: None)
    assert "does not support this computer" in text(d.call("get_app_state", {"app": "x"}, "c"))
    status = json.loads(text(d.call("setup_status", {}, "c")))
    assert status["supported"] is False


def test_another_chat_gets_a_fresh_helper(rig):
    r = rig(answers=(ALLOW, ALLOW))
    r.call("get_app_state", {"app": "Editor"}, session="a")
    first = r.d.helper.process.pid
    assert "another chat" in text(r.call("get_app_state", {"app": "Editor"}, session="b"))
    r.d.grants.end("a")
    assert r.d.helper is None
    assert not r.call("get_app_state", {"app": "Editor"}, session="b").get("isError")
    assert r.d.helper.process.pid != first
    refused = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"}, session="a")
    assert refused["isError"]


def test_busy_desktop_is_refused(rig, tmp_path):
    r = rig()
    other = DesktopLock(r.lock.path)
    assert other.acquire()
    try:
        result = r.call("get_app_state", {"app": "Editor"})
        assert "Biorouter Copilot is using this computer" in text(result) and r.cards == []
    finally:
        other.release()


def test_setup_tools_need_no_card(rig):
    r = rig()
    status = json.loads(text(r.call("setup_status")))
    assert status["target"] == "linux-x64" and status["helper"]["verified"] is True
    assert "open_permission_setup is for macOS" in text(r.call("open_permission_setup"))
    assert r.cards == []


def test_setup_status_answers_in_json_when_a_check_fails(rig, monkeypatch):
    r = rig()

    def broken():
        raise RuntimeError("secret diagnostic")

    monkeypatch.setattr(r.d, "question_refusal", broken)
    result = r.call("setup_status")
    status = json.loads(text(result))
    assert result["isError"] is True
    assert status["ready"] is False and status["supported"] is False
    assert "secret diagnostic" not in text(result) and status["extension"]["name"] == DISPLAY_NAME


def test_setup_status_only_returns_known_readiness_fields(rig, monkeypatch):
    r = rig()
    out = json.dumps({"state": "ready", "accessibility": True, "message": "secret diagnostic",
                      "private": "secret diagnostic", "screen_recording": "secret diagnostic"})
    monkeypatch.setattr(dispatch, "run_cli", lambda *a, **kw: (0, out, "secret diagnostic"))
    report = text(r.call("setup_status"))
    assert "secret diagnostic" not in report
    status = json.loads(report)
    assert status["ready"] is True
    assert status["doctor"]["accessibility"] is True


def test_setup_tools_reject_arguments_and_serve_onboarding(rig):
    r = rig()
    result = r.call("setup_status", {"unused": True})
    assert result["isError"]
    r.d.target = "darwin-arm64"
    r.d.environ["BIOROUTER_SERVE_UI"] = "1"
    result = r.call("open_permission_setup")
    assert result["isError"] and text(result) == consent.SERVE_REFUSAL


def test_setup_status_reports_an_unwritable_executable_in_json(rig, monkeypatch):
    """The live drive's failure: a chmod the OS refuses must come back as setup_status JSON."""
    import os

    from opencomputeruseagent import payload as payload_module

    r = rig()
    os.chmod(r.d.payload.executable, 0o644)

    def refuse(path, mode):
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(payload_module.os, "chmod", refuse)
    status = json.loads(text(r.call("setup_status")))
    assert status["ready"] is False and status["helper"] == {"verified": False}
    assert "could not be made executable" in status["message"]


# -- one action at a time, and what a cancel ends -------------------------------------------
def test_an_action_while_another_action_of_the_chat_runs_is_refused(rig):
    r = rig(FAKE_MODE="slow", FAKE_DELAY="1.0", FAKE_SLOW_TOOLS="click")
    r.call("get_app_state", {"app": "Editor"})
    first = r.d.admit("click", "chat-1")
    second = r.d.admit("type_text", "chat-1")
    assert not first.refused and second.refused
    results = {}
    click = {"app": "Editor", "element_index": "0", "click_method": "accessibility"}
    runner = threading.Thread(target=lambda: results.update(click=r.call("click", click, ticket=first)))
    runner.start()
    refused = r.call("type_text", {"app": "Editor", "text": "x"}, ticket=second)
    runner.join(10)
    assert refused["isError"] and text(refused) == OVERLAP_REFUSAL
    assert not results["click"].get("isError"), text(results["click"])
    # The server owns the reservation until it commits the response.
    assert r.d.admit("type_text", "chat-1").refused
    r.d.release(first)
    assert not r.call("type_text", {"app": "Editor", "text": "x"}).get("isError")


def test_looks_and_other_chats_are_not_held_back_by_a_running_action(rig):
    r = rig()
    held = r.d.admit("click", "chat-1")
    try:
        assert not r.d.admit("get_app_state", "chat-1").refused
        assert not r.d.admit("list_apps", "chat-1").refused
        other = r.d.admit("click", "chat-2")
        assert not other.refused
        r.d.release(other)
    finally:
        r.d.release(held)
    assert not r.d.admit("click", "chat-1").refused


def test_a_cancel_ends_the_chats_access_helper_and_lock(rig):
    r = rig(answers=(ALLOW, ALLOW), FAKE_MODE="honor_cancel", FAKE_DELAY="10", FAKE_SLOW_TOOLS="click")
    assert not r.call("get_app_state", {"app": "Editor"}, cancel=threading.Event()).get("isError")
    helper = r.d.helper
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    began = time.monotonic()
    result = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"}, cancel=cancel)
    assert time.monotonic() - began < 6
    assert result["isError"] and text(result) == CANCELLED_CALL
    assert r.d.grants.level("chat-1") == 0 and not r.lock.held and r.d.helper is None and not helper.alive
    assert r.d.observed == {}
    assert not r.call("get_app_state", {"app": "Editor"}).get("isError")
    assert len(r.cards) == 2  # the next call asked again


def test_a_call_cancelled_before_it_reaches_the_helper_never_starts(rig, tmp_path):
    log = tmp_path / "fake.log"
    r = rig(FAKE_LOG=str(log))
    r.call("get_app_state", {"app": "Editor"})
    cancel = threading.Event()
    cancel.set()
    result = r.call("click", {"app": "Editor", "element_index": "0", "click_method": "accessibility"}, cancel=cancel)
    assert result["isError"] and text(result) == CANCELLED_CALL
    calls = [json.loads(line)["message"]["params"]["name"] for line in log.read_text().splitlines()
             if json.loads(line).get("message", {}).get("method") == "tools/call"]
    assert calls == ["get_app_state"]


def test_a_cancelled_call_asks_nothing(rig):
    r = rig()
    cancel = threading.Event()
    cancel.set()
    result = r.call("get_app_state", {"app": "Editor"}, cancel=cancel)
    assert result["isError"] and "cancelled" in text(result) and r.cards == [] and not r.lock.held


# -- the terminal interface that cannot show the card ---------------------------------------
def test_the_terminal_interface_is_refused_before_any_card(rig):
    r = rig(question=host.TUI_REFUSAL)
    result = r.call("get_app_state", {"app": "Editor"})
    assert result["isError"] and text(result) == host.TUI_REFUSAL
    assert r.cards == [] and not r.lock.held and r.d.helper is None
    status = json.loads(text(r.call("setup_status")))
    assert status["question"] == host.TUI_REFUSAL


def test_permission_setup_reports_the_two_grants_and_never_the_helpers_diagnostics(rig, monkeypatch):
    from opencomputeruseagent import dispatch

    r = rig()
    r.d.target = "darwin-arm64"
    locked_use = ("Locked Use: stage=off, enabled=false, available=false, session=unlocked\n"
                  "Authorization plugin: installed=unknown, bundled=unknown\nOther authorization plugins: none detected")
    replies = {
        "granted": (0, "Permissions: accessibility=granted, screenRecording=granted\n" + locked_use, ""),
        "missing": (0, "Permissions: accessibility=granted, screenRecording=missing\n" + locked_use, ""),
        "silent": (1, "", "launch failed: " + locked_use),
    }
    for case, reply in replies.items():
        monkeypatch.setattr(dispatch, "run_cli", lambda *a, reply=reply, **k: reply)
        result = r.call("open_permission_setup")
        body = text(result)
        assert "Locked Use" not in body and "Authorization plugin" not in body, case
        if case == "granted":
            assert not result.get("isError") and "already granted" in body and "no window was opened" in body
        elif case == "missing":
            assert not result.get("isError") and "Grant Screen Recording to" in body and "Accessibility and" not in body
        else:
            assert result.get("isError") and "did not answer (exit 1)" in body
    assert r.cards == []
