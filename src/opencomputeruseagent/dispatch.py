"""What one tool call does: check, ask, refuse, forward to the helper, frame the answer."""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

from . import APP_NAME, DISPLAY_NAME, PATCH_REVISION, UPSTREAM_VERSION, __version__, consent, framing, guard, host, procs, schema, tools
from .desktop_lock import DesktopLock
from .helper import CALL_TIMEOUT, Cancelled, Helper, HelperError, run_cli
from .payload import (INSTALL_ROOT, UNSUPPORTED, Payload, PayloadError, describe_platform, is_serve_daemon,
                      executable_for, missing_session_variables, plain_path, target as detect_target)

NEEDS_OBSERVATION = ("click", "perform_secondary_action", "scroll", "drag", "type_text", "press_key", "set_value")
KEYBOARD = ("type_text", "press_key")
STALE_REFUSAL = ("Run get_app_state for the app in this chat first. An action needs a fresh look at the app, "
                 "and a failed or uncertain action counts as a change.")
OVERLAP_REFUSAL = ("Another action in this chat was still running, so this one did nothing. Open Computer Use "
                   "for Biorouter runs one action at a time: send the next action after the last one's result, which "
                   "shows the app as it is now.")
CANCELLED_CALL = ("The call was cancelled, so Open Computer Use for Biorouter stopped and ended this chat's access. Its "
                  "outcome is uncertain: the next call asks the person again, then run get_app_state before "
                  "trying anything again.")
CAPTURE_REFUSAL = ("The window could not be verified, so its image was withheld. Run screen_capture with "
                   "list_only to check the window.")
STATE_IDENTITY_REFUSAL = "The app owner could not be verified, so its state was withheld. Run get_app_state again."
LINUX_POINTER_REFUSAL = ("Linux cannot verify which window receives desktop pointer input. Drag and pointer "
                         "clicks are refused. Use an element_index with click_method set to accessibility.")
HELPER_REFUSAL = "The helper could not complete the request. Run setup_status to check readiness."


class Ticket:
    """A tools/call admitted in arrival order (`Dispatcher.admit`). `refused` means another
    action of the same chat was in flight when it arrived."""

    def __init__(self, session=None, refused=False):
        self.session, self.refused = session, refused


DETECT = object()


class Observation:
    def __init__(self, facts, title, executable):
        self.facts, self.title, self.executable = facts, title, executable


class Dispatcher:
    def __init__(self, ask=None, environ=None, root=INSTALL_ROOT, lock=None, log=None, target=DETECT,
                 helper_factory=Helper, identity=None, clock=time.monotonic, question_refusal=None):
        self.environ = os.environ if environ is None else environ
        self.root = root
        self.log = log or (lambda message: None)
        self.target = detect_target() if target is DETECT else target
        self.payload = Payload(self.target, root) if self.target else None
        self.helper_factory = helper_factory
        self.helper = None
        self.helper_owner = None
        self.helper_lock = threading.Lock()
        self.observed = {}
        self.desktop = lock or DesktopLock()
        helper_paths = [str(self.payload.directory.parent)] if self.payload else []
        self.identity = identity or guard.CachedIdentity(helper_paths)
        self.question_refusal = question_refusal or host.CachedQuestionRefusal(self.environ)
        self.grants = consent.Grants(ask or (lambda params, cancel: {"action": "cancel"}),
                                     self.desktop.acquire, self.desktop.release, self._owner_ended, clock=clock,
                                     question_refusal=self.question_refusal)
        self._stop = threading.Event()
        self._acting = set()
        self._acting_lock = threading.Lock()

    # -- lifetime ---------------------------------------------------------
    def startup(self):
        """Clean up what an earlier install or a killed wrapper left behind."""
        if not self.payload:
            return
        try:
            stale = self.payload.stale_version_dirs()
            if stale and self.target.startswith("darwin-"):
                end_app_agents([d for d in stale])
            self.payload.remove_stale()
        except OSError:
            self.log("cleanup failed")
        threading.Thread(target=self._reaper, daemon=True).start()

    def _reaper(self):
        while not self._stop.wait(30):
            self.grants.expire()

    def shutdown(self):
        self._stop.set()
        self.grants.end_all()
        self._stop_helper()
        if self.payload and self.target.startswith("darwin-"):
            # The app agent is not our child: end it unless another wrapper of this install uses it.
            if (plain_path(self.payload.root, ("payload", self.target, self.payload.version), directory=True)
                    and not other_proxies_running(self.payload)):
                end_app_agents([self.payload.directory])

    def _owner_ended(self, session):
        self.observed.pop(session, None)
        self._stop_helper()

    def _stop_helper(self):
        if self.helper is not None:
            self.helper.stop()
            self.helper, self.helper_owner = None, None

    def _helper_for(self, session):
        """The helper for this chat. A chat taking over the desktop gets a fresh helper, so
        no app state crosses from one chat to another."""
        if self.helper is not None and (self.helper_owner != session or not self.helper.alive):
            self._stop_helper()
            self.observed = {}
        if self.helper is None:
            # A new helper knows no app state, so nothing observed before it counts.
            self.observed = {}
            helper = self.helper_factory(self.payload, environ=self.environ, log=self.log)
            # Retain the handle if startup and its cleanup both fail.
            self.helper = helper
            self.helper_owner = session
            self.helper = helper.start()
        return self.helper

    # -- one call ---------------------------------------------------------
    def admit(self, name, session):
        """Admit a call in the order it arrived, before its thread starts (the server calls this
        from its reader). An action while another action of the same chat is still in flight
        is refused: Biorouter runs a batch of tool calls at once, so without this rule a batch
        of actions would run in whatever order its threads won the helper, each planned on a
        state the one before it changed. If a Stop notification arrives, cancellation ends the
        chat's access. If none arrives, at most the one running action can finish."""
        if tools.kind_of(name) != tools.ACT or not session:
            return Ticket()
        with self._acting_lock:
            if session in self._acting:
                return Ticket(refused=True)
            self._acting.add(session)
        return Ticket(session)

    def cancelled(self, session):
        """Biorouter cancelled a call of this chat after it had already finished (its result is
        dropped unseen): the cancel still ends the chat's access, as one that arrives in time does."""
        if session:
            self.grants.end(session)

    def release(self, ticket):
        if ticket is not None and ticket.session is not None:
            with self._acting_lock:
                self._acting.discard(ticket.session)
            ticket.session = None

    def call(self, name, arguments, session, cancel=None, ticket=None):
        owns_ticket = ticket is None
        if owns_ticket:
            ticket = self.admit(name, session)
        try:
            if ticket.refused:
                return framing.error_result(OVERLAP_REFUSAL)
            return self._call(name, arguments, session, cancel)
        except consent.Refusal as refusal:
            return framing.error_result(str(refusal))
        except (PayloadError, HelperError) as error:
            return framing.error_result(str(error))
        except Cancelled:
            # Design 5.7: a cancel ends the chat's grant, its helper, its stored app state and
            # the desktop lock, so whatever comes next asks the person again.
            if session:
                self.grants.end(session)
            return framing.error_result(CANCELLED_CALL)
        finally:
            if owns_ticket:
                self.release(ticket)

    def _call(self, name, arguments, session, cancel):
        kind = tools.kind_of(name)
        if kind is None:
            return framing.error_result("Unknown tool")
        if not isinstance(arguments, dict):
            return framing.error_result("arguments must be an object")
        if kind == tools.SETUP:
            if arguments:
                return framing.error_result("This tool takes no arguments.")
            return self.setup_status_result() if name == "setup_status" else self.open_permission_setup()
        contract = tools.load_contract()
        problems = schema.errors(arguments, contract[name])
        if problems:
            return framing.error_result("Invalid arguments: " + "; ".join(problems))
        if not self.target:
            return framing.error_result(UNSUPPORTED.format(detail=describe_platform()))
        if is_serve_daemon(self.environ):
            return framing.error_result(consent.SERVE_REFUSAL)
        missing = missing_session_variables(self.target, self.environ)
        if missing:
            return framing.error_result("Open Computer Use for Biorouter needs a signed-in desktop session, and "
                                        f"{', '.join(missing)} is not set. Run setup_status for details.")
        refusal = self._refuse_arguments(name, arguments)
        if refusal:
            return framing.error_result(refusal)
        app = arguments.get("app")
        if isinstance(app, str) and guard.query_names_protected(app):
            return framing.error_result(guard.SECURITY_PROMPT_REFUSAL if guard.is_security_prompt(
                guard.Facts(app, app, 0)) else guard.OWN_REFUSAL)
        needed = consent.ACT if kind == tools.ACT else consent.LOOK
        self.grants.ensure(session, needed, cancel)
        with self.helper_lock:
            try:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()  # cancelled while it waited: never start it
                helper = self.grants.start_helper(session, needed, lambda: self._helper_for(session))
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                if name in NEEDS_OBSERVATION:
                    refusal = self._refuse_target(name, app, session)
                    if refusal:
                        return framing.error_result(refusal)
                if name in KEYBOARD and self.target.startswith("darwin-") and guard.secure_input_enabled():
                    return framing.error_result(guard.SECURE_INPUT_REFUSAL)
                if name == "screen_capture" and not arguments.get("list_only"):
                    return self._capture(helper, arguments, cancel)
                result = helper.call_tool(name, arguments, timeout=CALL_TIMEOUT, cancel=cancel)
            except Cancelled:
                # Ended while the helper lock is still held, so no call queued behind this one
                # can act on the grant the cancel ends.
                self._forget(session, app)
                self.grants.end(session)
                raise
            except HelperError:
                self._forget(session, app)
                raise
            return self._after(name, arguments, session, result)

    def _refuse_arguments(self, name, arguments):
        for value in arguments.values():
            if isinstance(value, str):
                refusal = guard.secret_refusal(value)
                if refusal:
                    return refusal
        for key in ("app", "window_title", "key"):
            if key in arguments and not arguments[key].strip():
                return f"{key} must not be blank."
        if name == "press_key" and guard.is_clipboard_chord(arguments.get("key", "")):
            return guard.CLIPBOARD_REFUSAL
        if self.target.startswith("linux-"):
            # Linux auto clicks can fall back to a desktop-wide mouse event. Accessibility
            # clicks either invoke the selected element's action or fail. Scroll uses AT-SPI
            # text scrolling or page keys after checking focus on the selected element.
            if name == "drag" or (name == "click" and (
                    arguments.get("click_method") != "accessibility" or not arguments.get("element_index", "").strip()
                    or "x" in arguments or "y" in arguments or arguments.get("mouse_button", "left") != "left")):
                return LINUX_POINTER_REFUSAL
        if name == "screen_capture" and not arguments.get("list_only"):
            if not arguments.get("window_title") or "display" in arguments:
                return guard.DISPLAY_CAPTURE_REFUSAL
            if not self.target.startswith("darwin-"):
                return ("Window images from screen_capture are unavailable on Windows and Linux because "
                        "they can include other apps. Use list_only for window names.")
        return None

    def _refuse_target(self, name, app, session):
        observation = self.observed.get(session, {}).get(app)
        if observation is None:
            return STALE_REFUSAL
        executable = None
        if self.target.startswith("darwin-"):
            executable = host.macos_executable(observation.facts.pid)
            if executable is None or executable != observation.executable:
                self._forget(session, app)
                return STALE_REFUSAL
        return self._refuse_facts(observation.facts, executable=executable, action=name, title=observation.title)

    def _refuse_facts(self, facts, *, executable=None, action=None, title=None):
        identity = self.identity.get()
        candidates = [facts]
        if executable is not None:
            if identity.owns_path(executable):
                return guard.OWN_REFUSAL
            names, bundle_id = host.macos_executable_names(executable)
            candidates.extend(guard.Facts(name, bundle_id, facts.pid) for name in names)
        if any(identity.owns(candidate) for candidate in candidates):
            return guard.OWN_REFUSAL
        if any(guard.is_security_prompt(candidate) for candidate in candidates):
            return guard.SECURITY_PROMPT_REFUSAL
        if action in guard.KEYBOARD_LIKE and any(guard.is_terminal(candidate) for candidate in candidates):
            return guard.TERMINAL_REFUSAL
        if action and any(guard.is_privacy_settings(candidate, title) for candidate in candidates):
            return guard.PRIVACY_SETTINGS_REFUSAL
        return None

    def _capture(self, helper, arguments, cancel):
        probe = helper.call_tool("screen_capture", {"window_title": arguments["window_title"], "list_only": True},
                                 timeout=CALL_TIMEOUT, cancel=cancel)
        target = capture_metadata(probe).get("target")
        facts = window_facts(target)
        if facts is None or type(target.get("id")) is not int or target["id"] <= 0:
            return framing.error_result(CAPTURE_REFUSAL)
        executable = host.macos_executable(facts.pid)
        refusal = self._refuse_facts(facts, executable=executable)
        if refusal:
            return framing.error_result(refusal)
        if executable is None:
            return framing.error_result(CAPTURE_REFUSAL)
        result = helper.call_tool("screen_capture", arguments, timeout=CALL_TIMEOUT, cancel=cancel)
        metadata = capture_metadata(result)
        actual = metadata.get("target")
        if window_facts(actual) != facts or actual.get("id") != target["id"]:
            return framing.error_result(CAPTURE_REFUSAL)
        actual_executable = host.macos_executable(facts.pid)
        if actual_executable != executable:
            return framing.error_result(CAPTURE_REFUSAL)
        refusal = self._refuse_facts(facts, executable=actual_executable)
        if refusal:
            return framing.error_result(refusal)
        content = [block for block in result.get("content") or []
                   if isinstance(block, dict) and block.get("type") == "image"]
        return framing.frame_result(capture_result(metadata, content))

    def _forget(self, session, app):
        self.observed.get(session, {}).pop(app, None)

    def _after(self, name, arguments, session, result):
        app = arguments.get("app")
        if result.get("isError"):
            self._forget(session, app)
            if name in NEEDS_OBSERVATION:
                if "password_field:" in framing.text_of(result):
                    return framing.error_result("password_field: Ask the person to enter their password.")
                return framing.error_result("The helper could not complete the action. Run get_app_state before retrying.")
            return framing.error_result(HELPER_REFUSAL)
        if name == "list_apps":
            return framing.frame_result(self._filter_list(result))
        if name == "screen_capture":
            return framing.frame_result(self._filter_topology(result, arguments), allow_images=False)
        state_text = framing.text_of(result)
        facts, title = guard.facts_from_state(state_text)
        if facts is None or facts.pid <= 0:
            self._forget(session, app)
            if name in NEEDS_OBSERVATION and state_text.strip() == "ok":
                return framing.text_result("The action completed. Run get_app_state again before the next action.")
            return framing.error_result("The helper did not identify the app. Run get_app_state again.")
        executable = None
        if self.target.startswith("darwin-"):
            executable = host.macos_executable(facts.pid)
            prior = self.observed.get(session, {}).get(app)
            if executable is None or (name in NEEDS_OBSERVATION and (
                    prior is None or facts.pid != prior.facts.pid or executable != prior.executable)):
                self._forget(session, app)
                return framing.error_result(STATE_IDENTITY_REFUSAL)
        refusal = self._refuse_facts(facts, executable=executable)
        if refusal:
            self._forget(session, app)
            return framing.error_result(refusal)
        self.observed.setdefault(session, {})[app] = Observation(facts, title, executable)
        # The Linux helper crops the root window, so a screenshot can contain other apps.
        return framing.frame_result(result, facts.name, allow_images=not self.target.startswith("linux-"))

    def _filter_list(self, result):
        identity = self.identity.get()
        blocks = framing.text_blocks(result)
        if framing.has_split_secret(blocks):
            return framing.text_result("No apps available to list.")
        listing = "\n".join(blocks)
        redacted = guard.redact_secrets(listing).splitlines()
        original = listing.splitlines()
        # A multiline redaction changes row boundaries. The remaining lines cannot be
        # paired with the original identities, so withhold this listing.
        if len(redacted) != len(original):
            return framing.text_result("No apps available to list.")
        kept = []
        for line, safe_line in zip(original, redacted):
            facts = guard.facts_from_list_line(line)
            if facts is not None and not (identity.owns(facts) or guard.is_security_prompt(facts)):
                kept.append(safe_line)
        return framing.text_result("\n".join(kept) if kept else "No apps available to list.")

    def _filter_topology(self, result, arguments):
        identity = self.identity.get()
        data = capture_metadata(result)
        if not isinstance(data.get("windows"), list):
            return framing.error_result(CAPTURE_REFUSAL)

        executables = {}

        def allowed(window):
            facts = window_facts(window)
            if facts is None:
                return False
            if self.target.startswith("darwin-"):
                if facts.pid not in executables:
                    executables[facts.pid] = host.macos_executable(facts.pid)
                executable = executables[facts.pid]
                return executable is not None and not self._refuse_facts(facts, executable=executable)
            return not (identity.owns(facts) or guard.is_security_prompt(facts))

        data["windows"] = [w for w in data["windows"] if allowed(w)]
        target = data.pop("target", None)
        if isinstance(target, dict):
            if arguments.get("window_title") or "pid" in target:
                if allowed(target):
                    data["target"] = target
            elif type(target.get("index")) is int:
                data["target"] = target
        return capture_result(data)

    # -- setup tools ------------------------------------------------------
    def setup_status_result(self):
        """setup_status as a tool result. Its text is always one JSON object: an internal error
        comes back as a JSON error result naming it, never as an empty or plain text answer."""
        try:
            return framing.text_result(json.dumps(self.setup_status(), indent=2, default=str))
        except Exception:  # a bug in a check must still answer in JSON
            self.log("setup_status failed")
            report = self._status_head()
            report.update(supported=False, ready=False, error="Setup check failed.",
                          message=f"{DISPLAY_NAME} could not check this computer.")
            return framing.error_result(json.dumps(report, indent=2, default=str))

    def _status_head(self):
        return {
            "extension": {"name": DISPLAY_NAME, "version": __version__,
                          "engine": f"Open Computer Use {UPSTREAM_VERSION}", "patch_revision": PATCH_REVISION},
            "computer": describe_platform(),
            "target": self.target,
            "supported": bool(self.target),
            "ready": False,
        }

    def setup_status(self):
        report = self._status_head()
        if not self.target:
            report["message"] = UNSUPPORTED.format(detail=describe_platform())
            return report
        if is_serve_daemon(self.environ):
            report["supported"] = False
            report["message"] = consent.SERVE_REFUSAL
            return report
        try:
            self.payload.verify()
            report["helper"] = {"verified": True}
        except (PayloadError, OSError) as error:
            report["supported"] = False
            report["helper"] = {"verified": False}
            report["message"] = str(error) if isinstance(error, PayloadError) else "The helper files could not be read."
            return report
        question = self.question_refusal()
        if question:
            report["question"] = question
        if self.target.startswith("linux-"):
            report["linux"] = linux_checks(self.target, self.environ)
            if report["linux"]["missing_session_variables"] or report["linux"]["missing_packages"]:
                report["supported"] = False
        try:
            code, out, _ = run_cli(self.payload, self.environ, ["doctor", "--json"], timeout=30)
            doctor = doctor_report(code, out, self.target)
        except (PayloadError, OSError, subprocess.SubprocessError):
            doctor = {"message": "The helper readiness check could not run."}
        report["doctor"] = doctor
        if self.target.startswith("darwin-"):
            report["macos"] = {
                "permissions_belong_to": APP_NAME,
                "accessibility": doctor.get("accessibility"),
                "screen_recording": doctor.get("screen_recording"),
                "note": f"Grant Accessibility and Screen Recording to \"{APP_NAME}\", not to Biorouter. "
                        "open_permission_setup opens its permission window.",
            }
        state = doctor.get("state")
        report["ready"] = state == "ready" and report["supported"]
        report["message"] = doctor.get("message") or report.get("message") or ""
        return report

    def open_permission_setup(self):
        if is_serve_daemon(self.environ):
            return framing.error_result(consent.SERVE_REFUSAL)
        if not self.target or not self.target.startswith("darwin-"):
            return framing.error_result("open_permission_setup is for macOS. On Windows and Linux the helper "
                                        "needs no permission grant; run setup_status instead.")
        try:
            code, out, _ = run_cli(self.payload, self.environ, ["doctor"], timeout=20)
        except subprocess.TimeoutExpired:
            return framing.error_result(f"The permission check timed out. Open Privacy & Security in System "
                                        f"Settings to check the grants for \"{APP_NAME}\".")
        except (PayloadError, OSError, subprocess.SubprocessError):
            return framing.error_result("The permission check could not run. Run setup_status for details.")
        granted = permission_states(out)
        if code != 0 or granted is None:
            return framing.error_result(f"The {APP_NAME} permission check did not answer (exit {code}). "
                                        "Run setup_status for details.")
        if granted and all(granted.values()):
            return framing.text_result(f"Accessibility and Screen Recording are already granted to \"{APP_NAME}\", "
                                       "so no window was opened. Run setup_status to confirm.")
        missing = [label for label, ok in granted.items() if not ok]
        need = " and ".join(missing) if missing else "Accessibility and Screen Recording"
        return framing.text_result(f"Opened the {APP_NAME} permission window. Grant {need} to \"{APP_NAME}\" "
                                   "(not to Biorouter), then run setup_status.")


PERMISSION_LINE = re.compile(r"^Permissions: accessibility=(granted|missing), screenRecording=(granted|missing)\s*$",
                             re.MULTILINE)


def capture_metadata(result):
    if not result.get("isError"):
        try:
            data = json.loads(framing.text_of(result))
            if isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
    return {}


def capture_result(metadata, images=()):
    """Filter decoded metadata strings before serializing them into the tool result."""
    def redact(value):
        if isinstance(value, str):
            return guard.redact_secrets(value)
        if isinstance(value, dict):
            return {guard.redact_secrets(key): redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    try:
        body = json.dumps(redact(metadata))
    except RecursionError:
        return framing.error_result(CAPTURE_REFUSAL)
    return {"content": [{"type": "text", "text": body}, *images]}


def window_facts(window):
    if not isinstance(window, dict):
        return None
    app, pid = window.get("app"), window.get("pid")
    if isinstance(app, str) and app.strip() and type(pid) is int and pid > 0:
        return guard.Facts(app, None, pid)
    return None


def doctor_report(code, out, target):
    report = {"exit_code": code}
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except (IndexError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return dict(report, message="The helper did not return a readiness report.")
    permission_message = (f"Check Accessibility and Screen Recording for \"{APP_NAME}\"."
                          if target.startswith("darwin-") else "Check desktop accessibility.")
    messages = {"ready": "The helper reports a ready desktop.", "os_permission_required": permission_message,
                "desktop_unavailable": "Run Biorouter in the signed-in desktop session.",
                "missing_dependency": "Check the listed desktop dependencies.",
                "unsupported_environment": "The helper does not support this desktop session."}
    state = data.get("state")
    if isinstance(state, str) and state in messages and (code == 0 or state != "ready"):
        report.update(state=state, message=messages[state])
    else:
        report["message"] = "The helper could not confirm desktop readiness."
    for key in ("accessibility", "screen_recording", "desktop_available", "capture_available"):
        if type(data.get(key)) is bool:
            report[key] = data[key]
    return report


def permission_states(out):
    """The two grants from the helper's doctor report, or None when it printed no such line.
    The rest of that report (the helper's Locked Use and authorization plugin diagnostics) is
    about features Biorouter does not use, so it is never shown."""
    match = PERMISSION_LINE.search(out or "")
    if not match:
        return None
    return {"Accessibility": match.group(1) == "granted", "Screen Recording": match.group(2) == "granted"}


LINUX_PROBE = (
    "import gi\n"
    "missing = []\n"
    "for name, version in (('Atspi', '2.0'), ('Gtk', '3.0'), ('Gdk', '3.0')):\n"
    "    try:\n"
    "        gi.require_version(name, version)\n"
    "        __import__('gi.repository', fromlist=[name])\n"
    "        getattr(__import__('gi.repository', fromlist=[name]), name)\n"
    "    except Exception:\n"
    "        missing.append(name)\n"
    "print(','.join(missing))\n"
)


def linux_checks(target_name, environ):
    from .payload import helper_environment

    session_type = environ.get("XDG_SESSION_TYPE", "").lower()
    result = {"session_type": session_type if session_type in ("x11", "wayland", "tty") else "",
              "missing_session_variables": missing_session_variables(target_name, environ),
              "missing_packages": []}
    if not os.path.exists("/usr/bin/python3"):
        result["missing_packages"] = ["python3"]
    else:
        env = helper_environment(target_name, environ, "/tmp", "probe")
        try:
            completed = subprocess.run(["/usr/bin/python3", "-I", "-c", LINUX_PROBE], capture_output=True,
                                       text=True, timeout=20, env=env)
            if completed.returncode != 0:
                result["missing_packages"] = ["PyGObject (python3-gi or python3-gobject)"]
            else:
                names = [n for n in completed.stdout.strip().split(",") if n]
                labels = {"Atspi": "AT-SPI typelib (gir1.2-atspi-2.0 or at-spi2-core)",
                          "Gtk": "GTK 3 typelib (gir1.2-gtk-3.0 or gtk3)", "Gdk": "GDK 3 typelib (gir1.2-gtk-3.0 or gtk3)"}
                result["missing_packages"] = [labels[n] for n in names if n in labels]
        except (OSError, subprocess.SubprocessError):
            result["missing_packages"] = ["could not run /usr/bin/python3"]
    if result["session_type"].lower() == "wayland":
        result["note"] = ("This is a Wayland session. The Linux wrapper allows accessibility clicks only and "
                          "withholds window images on both X11 and Wayland.")
    if result["missing_packages"]:
        result["install"] = {
            "apt": "sudo apt install python3 python3-gi gir1.2-atspi-2.0 gir1.2-gtk-3.0 at-spi2-core",
            "dnf": "sudo dnf install python3 python3-gobject at-spi2-core gtk3",
            "zypper": "sudo zypper install python3 python3-gobject typelib-1_0-Atspi-2_0 typelib-1_0-Gtk-3_0 at-spi2-core",
            "pacman": "sudo pacman -S python python-gobject at-spi2-core gtk3",
        }
    return result


def _agent_paths(directories):
    parts = tuple(executable_for("darwin-arm64").split("/"))
    paths = [plain_path(directory, parts) for directory in directories]
    return [os.path.realpath(path) for path in paths if path is not None]


def _real_exe(row):
    """A process's executable as a real path. LaunchServices reports the agent by its resolved
    path (`/private/var/...` for a folder reached as `/var/...`), so both sides are resolved."""
    if os.path.basename(row.exe) != "ocu":
        return row.exe
    try:
        return os.path.realpath(row.exe)
    except (OSError, ValueError):
        return row.exe


def end_app_agents(directories, rows=None):
    """End the macOS app agents started from these payload folders.

    The agent is launched through LaunchServices, so its parent is launchd, not this wrapper.
    Only a process whose executable is exactly one of these paths and whose parent is launchd is
    ended: the same exact path rule Biorouter's own retired helper cleanup uses."""
    if sys.platform != "darwin":
        return []
    paths = set(_agent_paths(directories))
    ended = []
    for row in rows if rows is not None else procs.table():
        if row.ppid == 1 and _real_exe(row) in paths:
            try:
                os.kill(row.pid, signal.SIGTERM)
                ended.append(row.pid)
            except (ProcessLookupError, PermissionError):
                pass
    return ended


def other_proxies_running(payload, rows=None):
    path = os.path.realpath(str(payload.executable))
    return any(row.ppid != 1 and _real_exe(row) == path for row in (rows if rows is not None else procs.table()))
