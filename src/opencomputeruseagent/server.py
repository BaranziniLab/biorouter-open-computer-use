"""The MCP server Biorouter talks to: newline delimited JSON-RPC over stdio.

It implements `initialize`, `ping`, `tools/list`, `tools/call` and `notifications/cancelled`,
and sends the client request `elicitation/create` for the consent card. Each tool call runs on
its own thread so the reader keeps taking messages, the card's answer among them.
"""
import itertools
import json
import os
import socket
import sys
import threading
import time

from . import DISPLAY_NAME, SERVER_NAME, __version__, framing, tools
from .consent import CARD_TIMEOUT

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-03-26"


class ClientRequestError(Exception):
    pass


class Server:
    def __init__(self, reader, writer, dispatcher_factory=None, log=None):
        self.reader = reader
        self.writer = writer
        self.log = log or (lambda message: None)
        self._write_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._calls = {}
        self._committed_responses = set()
        self._calls_lock = threading.Lock()
        self._shutdown_condition = threading.Condition()
        self._shutdown_in_progress = False
        self._shutdown_complete = False
        self._admission_lock = threading.Lock()
        self._active_cancels = {}
        self._shutting_down = False
        self.client_capabilities = {}
        if dispatcher_factory is None:
            from .dispatch import Dispatcher

            dispatcher_factory = lambda ask, log: Dispatcher(ask=ask, log=log)  # noqa: E731
        self.dispatcher = dispatcher_factory(self.ask, self.log)
        self._tools = tools.advertised()

    # -- output -----------------------------------------------------------
    def send(self, message):
        line = _wire_line(message)
        with self._write_lock:
            self._write(line)

    def _write(self, line):
        self.writer.write(line)
        self.writer.flush()

    def respond(self, request_id, result=None, error=None):
        message = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result if result is not None else {}
        self.send(message)

    # -- client requests (the consent card) -------------------------------
    def ask(self, params, cancel=None, timeout=CARD_TIMEOUT):
        """Send `elicitation/create` and wait for the person's answer."""
        if cancel is not None and cancel.is_set():
            return {"action": "cancel"}  # the call was cancelled before its card went out
        request_id = f"ocua-{next(self._ids)}"
        slot = {"event": threading.Event(), "message": None}
        with self._pending_lock:
            self._pending[request_id] = slot
        try:
            self.send({"jsonrpc": "2.0", "id": request_id, "method": "elicitation/create", "params": params})
            deadline = time.monotonic() + timeout
            while not slot["event"].wait(0.1):
                if cancel is not None and cancel.is_set():
                    return {"action": "cancel"}
                if time.monotonic() >= deadline:
                    raise ClientRequestError("no answer")
            message = slot["message"]
            if "error" in message:
                raise ClientRequestError("The client could not show the consent question.")
            return message.get("result") or {}
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    # -- input ------------------------------------------------------------
    def serve(self):
        self.dispatcher.startup()
        try:
            for line in self.reader:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line, parse_constant=_invalid_constant)
                except (ValueError, RecursionError):
                    self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue
                if isinstance(message, list):
                    if not message:
                        self.respond(None, error={"code": -32600, "message": "Invalid request"})
                    for item in message:
                        self.handle(item)
                else:
                    self.handle(message)
        finally:
            self.shutdown()
        return 0

    def shutdown(self):
        with self._shutdown_condition:
            while self._shutdown_in_progress and not self._shutdown_complete:
                self._shutdown_condition.wait()
            if self._shutdown_complete:
                return
            self._shutdown_in_progress = True
        with self._admission_lock:
            self._shutting_down = True
            cancellations = list(self._active_cancels.values())
        for cancel in cancellations:
            cancel.set()
        while True:
            try:
                self.dispatcher.shutdown()
            except Exception:
                self.log("helper shutdown failed; retrying")
                time.sleep(1)
            else:
                with self._shutdown_condition:
                    self._shutdown_complete = True
                    self._shutdown_condition.notify_all()
                return

    def handle(self, message):
        if not isinstance(message, dict):
            self.respond(None, error={"code": -32600, "message": "Invalid request"})
            return
        request_id = message.get("id")
        valid_id = request_id is None or (isinstance(request_id, (str, int)) and not isinstance(request_id, bool))
        if message.get("jsonrpc") != "2.0" or not valid_id:
            self.respond(None, error={"code": -32600, "message": "Invalid request"})
            return
        if "method" not in message:
            # A response to one of our requests.
            if "id" not in message or (("result" in message) == ("error" in message)):
                return
            with self._pending_lock:
                slot = self._pending.pop(request_id, None)
                if slot is not None:
                    slot["message"] = message
                    slot["event"].set()
            return
        method = message.get("method")
        if not isinstance(method, str):
            self.respond(request_id, error={"code": -32600, "message": "Invalid request"})
            return
        if request_id is None and not method.startswith("notifications/"):
            return
        params = message.get("params", {})
        if not isinstance(params, dict):
            if request_id is not None:
                if method == "tools/call":
                    self.respond(request_id, framing.error_result("Invalid arguments"))
                else:
                    self.respond(request_id, error={"code": -32602, "message": "Invalid params"})
            return
        if method == "initialize":
            capabilities = params.get("capabilities", {})
            if not isinstance(capabilities, dict):
                self.respond(request_id, error={"code": -32602, "message": "Invalid params"})
                return
            self.client_capabilities = capabilities
            self.dispatcher.grants.can_ask = "elicitation" in self.client_capabilities
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            self.respond(request_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": DISPLAY_NAME, "version": __version__},
                "instructions": tools.INSTRUCTIONS,
            })
        elif method == "ping":
            if request_id is not None:
                self.respond(request_id, {})
        elif method == "tools/list":
            self.respond(request_id, {"tools": self._tools})
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str):
                self.respond(request_id, error={"code": -32602, "message": "Invalid params"})
                return
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                self.respond(request_id, framing.error_result("arguments must be an object"))
                return
            session = _session_of(params)
            cancel = threading.Event()
            with self._calls_lock:
                duplicate = request_id in self._calls
                ending = session is not None and any(
                    active_session == session and active_cancel.is_set()
                    for active_cancel, active_session in self._calls.values()
                )
                with self._admission_lock:
                    shutting_down = self._shutting_down
                    if not duplicate and not ending and not shutting_down:
                        self._calls[request_id] = cancel, session
                        self._active_cancels[request_id] = cancel
            if shutting_down:
                self.respond(request_id, framing.error_result("Computer use is shutting down."))
                return
            if duplicate:
                self.respond(None, error={"code": -32600, "message": "Request id already active"})
                return
            if ending:
                self.respond(request_id, framing.error_result("This chat is ending its computer use access. Try again."))
                return
            # Admitted here, in the reader, so calls are admitted in the order they arrived.
            admit = getattr(self.dispatcher, "admit", None)
            ticket = admit(name, session) if admit else None
            threading.Thread(target=self._run_call, args=(request_id, name, arguments, session, cancel, ticket),
                             daemon=True).start()
        elif method == "notifications/cancelled":
            cancelled_id = params.get("requestId")
            if not isinstance(cancelled_id, (str, int)) or isinstance(cancelled_id, bool):
                return
            with self._calls_lock:
                active = self._calls.get(cancelled_id)
                if active is not None and cancelled_id not in self._committed_responses:
                    active[0].set()
        elif method.startswith("notifications/"):
            return
        elif request_id is not None:
            self.respond(request_id, error={"code": -32601, "message": "Method not found"})

    def _run_call(self, request_id, name, arguments, session, cancel, ticket):
        try:
            if ticket is not None:
                result = self.dispatcher.call(name, arguments, session, cancel, ticket=ticket)
            else:
                result = self.dispatcher.call(name, arguments, session, cancel)
        except Exception:  # a bug must still answer the call without exposing its details
            self.log("tool call failed")
            result = framing.error_result(f"{DISPLAY_NAME} failed.")
        try:
            if not cancel.is_set():
                line = _wire_line({"jsonrpc": "2.0", "id": request_id,
                                   "result": result if result is not None else {}})
                # Commit the reply only after obtaining its turn at the writer.
                with self._write_lock:
                    with self._calls_lock:
                        committed = not cancel.is_set()
                        if committed:
                            self._committed_responses.add(request_id)
                    if committed:
                        try:
                            self._write(line)
                        except (OSError, ValueError):
                            cancel.set()
                            raise
                        with self._calls_lock:
                            self._finish_call(request_id, ticket)
                        return
        except (OSError, TypeError, ValueError, RecursionError):
            self.log("tool response failed")
            with self._calls_lock:
                cancel.set()
        try:
            on_cancel = getattr(self.dispatcher, "cancelled", None)
            if on_cancel is not None:
                on_cancel(session)
        except Exception:
            self.log("tool access cleanup failed")
        finally:
            with self._calls_lock:
                self._finish_call(request_id, ticket)

    def _finish_call(self, request_id, ticket):
        release = getattr(self.dispatcher, "release", None)
        if ticket is not None and release is not None:
            release(ticket)
        self._calls.pop(request_id)
        self._committed_responses.discard(request_id)
        with self._admission_lock:
            self._active_cancels.pop(request_id, None)


def _wire_line(message):
    return json.dumps(message, separators=(",", ":"), ensure_ascii=True) + "\n"


def _invalid_constant(_value):
    raise ValueError("invalid JSON constant")


def _session_of(params):
    meta = params.get("_meta") if isinstance(params, dict) else None
    session = meta.get("biorouter-session-id") if isinstance(meta, dict) else None
    return session if isinstance(session, str) and session else None


def _log(message):
    try:
        sys.stderr.write(f"[opencomputeruseagent] {message}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def run_stdio():
    reader = open(sys.stdin.fileno(), "r", encoding="utf-8", errors="replace", closefd=False, newline="\n")
    writer = open(sys.stdout.fileno(), "w", encoding="utf-8", closefd=False, newline="\n")
    # Nothing else may write to stdout: it carries the protocol.
    sys.stdout = sys.stderr
    server = Server(reader, writer, log=_log)

    signal_reader, signal_writer = socket.socketpair()
    signal_writer.setblocking(False)

    def stop(_signum, _frame):
        try:
            signal_writer.send(b"x")
        except (BlockingIOError, OSError):
            pass

    def stop_on_signal():
        try:
            if signal_reader.recv(1):
                server.shutdown()
                os._exit(0)
        finally:
            signal_reader.close()

    threading.Thread(target=stop_on_signal, daemon=True).start()

    import signal

    previous_handlers = {}
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        if hasattr(signal, name):
            signum = getattr(signal, name)
            try:
                previous_handlers[signum] = signal.signal(signum, stop)
            except (OSError, ValueError):
                pass
    try:
        return server.serve()
    except KeyboardInterrupt:
        server.shutdown()
        return 0
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)
        signal_writer.close()
