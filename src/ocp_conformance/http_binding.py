"""The HTTP binding (specification: basic/bindings/http, HTTP), with the Python standard library's client.

No redirects are followed and nothing is retried, as the binding's reference clients do.
"""

from __future__ import annotations

import http.client
import json
import uuid
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from . import schema
from .binding import USER_AGENT, Reply

if TYPE_CHECKING:
    from .runner import Runner

ROUTES = {
    "get_capability": ("GET", "/v1/capability"),
    "get_input_schema": ("POST", "/v1/input-schema"),
    "validate": ("POST", "/v1/validate"),
    "solve": ("POST", "/v1/solve"),
    "start_solve_job": ("POST", "/v1/solve-jobs"),
    "get_solve_job": ("GET", "/v1/solve-jobs/{jobId}"),
    "cancel_solve_job": ("POST", "/v1/solve-jobs/{jobId}/cancel"),
    "evaluate": ("POST", "/v1/evaluate"),
}

# Error code to HTTP status (HTTP binding): every Failure has a non-2xx status. LIMIT_EXCEEDED is 413 for a
# request too large, 429 for limits on calls or jobs, and 500 for an answer too large; which applies depends on
# the limit, so any of the three is accepted.
FAILURE_STATUS = {
    "INVALID_REQUEST": {400},
    "UNAUTHENTICATED": {401},
    "FORBIDDEN": {403},
    "NOT_FOUND": {404},
    "SOLVE_ID_CONFLICT": {422},
    "LIMIT_EXCEEDED": {413, 429, 500},
    "VERSION_MISMATCH": {422},
    "DOCUMENT_UNAVAILABLE": {422},
    "UNSUPPORTED_EXTENSION": {422},
    "DEADLINE_EXCEEDED": {504},
    "EXECUTION_ERROR": {500},
}
RULE = "basic/bindings/http"


class HttpBinding:
    name = "HTTP"
    key = "http"
    sends_surrogates = True

    def __init__(self, base_url: str, timeout: float = 120) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"not an http(s) URL: {base_url}")
        self.parts = parts
        self.prefix = parts.path.rstrip("/")
        self.timeout = timeout
        self.replies: list[Reply] = []

    def offers(self, operation: str) -> bool | None:
        return None  # HTTP has no listing of paths; a path not offered answers 404

    def close(self) -> None:
        pass

    def send(self, method: str, path: str, body: bytes | None) -> tuple[int | None, bytes, str | None]:
        """One HTTP exchange: (status, body, error). No redirect is followed."""
        cls = http.client.HTTPSConnection if self.parts.scheme == "https" else http.client.HTTPConnection
        connection = cls(self.parts.hostname, self.parts.port, timeout=self.timeout)
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, self.prefix + path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read(), None
        except (OSError, http.client.HTTPException) as exc:
            return None, b"", f"the HTTP request failed: {type(exc).__name__}: {exc}"
        finally:
            connection.close()

    def call(self, operation: str, message: dict | None) -> Reply:
        method, path = ROUTES[operation]
        if "{jobId}" in path:
            path = path.replace("{jobId}", quote(str((message or {}).get("jobId", "")), safe=""))
        wanted = (message or {}).get("problemDefinition") if operation == "get_capability" else None
        if wanted:  # http-mcp.mdx, HTTP: the query parameters name a served version
            path += f"?problemDefinition={quote(wanted['id'], safe='')}&version={quote(wanted['version'], safe='')}"
        body = json.dumps(message).encode() if method == "POST" else None
        status, data, error = self.send(method, path, body)
        reply = self.reply(operation, message, status, data, error)
        reply.closed_while_sending = bool(error) and body is not None and _closed(error)
        if reply.message is not None:
            expected = self.expected_status(operation, reply.message)
            if expected and status not in expected:
                reply.binding_problems.append(
                    f"{method} {path} answered {reply.describe()} with HTTP {status}, expected {_one_of(expected)}"
                )
        self.replies.append(reply)
        return reply

    def send_body(self, operation: str, body: bytes) -> Reply:
        method, path = ROUTES[operation]
        status, data, error = self.send(method, path, body)
        reply = self.reply(operation, None, status, data, error)
        reply.probe = True
        reply.closed_while_sending = bool(error) and _closed(error)
        if reply.closed_while_sending:
            reply.unreachable = False
        if reply.message is not None:
            expected = self.expected_status(operation, reply.message)
            # A request over the size limit is answered with 413 (http-mcp, Size limits).
            if reply.failure_code == "LIMIT_EXCEEDED":
                expected = {413}
            if expected and status not in expected:
                reply.binding_problems.append(
                    f"a {len(body)}-byte {method} {path} answered {reply.describe()} with HTTP {status}, "
                    f"expected {_one_of(expected)}"
                )
        self.replies.append(reply)
        return reply

    def reply(self, operation: str, request: dict | None, status: int | None, data: bytes, error: str | None) -> Reply:
        found = self._reply(operation, request, status, data, error)
        found.status, found.size = status, (len(data) if status is not None else None)
        return found

    def _reply(self, operation: str, request: dict | None, status: int | None, data: bytes, error: str | None) -> Reply:
        if error:
            return Reply(operation, request, problem=error, unreachable=status is None)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return Reply(operation, request, problem=f"HTTP {status}: the body is not UTF-8")
        try:
            message = schema.loads_strict(text)
        except schema.NotStrictJson as exc:
            return Reply(
                operation, request, problem=f"HTTP {status}: the body is not strict JSON ({exc}): {text[:120]!r}"
            )
        if not isinstance(message, dict):
            return Reply(operation, request, problem=f"HTTP {status}: the body is not a JSON object")
        return Reply(operation, request, message=message)

    @staticmethod
    def expected_status(operation: str, message: dict) -> set[int] | None:
        """The HTTP statuses the binding allows for this answer; None when it does not say (an extension's code)."""
        if message.get("kind") == "Failure":
            error = message.get("error")
            return FAILURE_STATUS.get(error.get("code")) if isinstance(error, dict) else None
        if operation == "start_solve_job" and message.get("kind") == "SolveJob":
            return {202}
        return {200}

    # Checks of the HTTP binding only ------------------------------------------------------------------------------

    def binding_checks(self, runner: Runner) -> None:
        request = runner.selection_request()
        probes = {
            "http-rejects-non-json": (
                "the body is not JSON",
                b"{not json",
            ),
            "http-rejects-duplicate-keys": (
                "the body repeats a key",
                _with_duplicate_kind(request) if request else None,
            ),
            "http-rejects-nonfinite-numbers": (
                "the body holds NaN",
                _with_nan(request) if request else None,
            ),
            "http-rejects-lone-surrogate": (
                "a string in the body holds a lone surrogate",
                _with_lone_surrogate(request) if request else None,
            ),
            "http-rejects-noncharacter": (
                "a string in the body holds the noncharacter U+FDD0",
                _with_probe_value(request, '"\\ufdd0"') if request else None,
            ),
            "http-rejects-overflowing-number": (
                "the body holds the number 1e400, whose nearest double is infinite",
                _with_probe_value(request, "1e400") if request else None,
            ),
        }
        for check_id, (what, body) in probes.items():
            if body is None:
                runner.not_tested(check_id, "protocol", RULE, "needs the capability's suggested selection")
                continue
            status, data, error = self.send("POST", "/v1/input-schema", body)
            reply = self.reply("get_input_schema", None, status, data, error)
            reply.probe = True
            expected = self.expected_status("get_input_schema", reply.message) if reply.message else None
            if expected and status not in expected:
                reply.binding_problems.append(
                    f"{what}: {reply.describe()} with HTTP {status}, expected {_one_of(expected)}"
                )
            self.replies.append(reply)
            runner.expect_failure(check_id, "protocol", RULE, reply, {"INVALID_REQUEST"}, f"when {what}")

        self._check_doubles_accepted(runner, request)

        path = f"/v1/not-an-operation-{uuid.uuid4().hex[:8]}"
        status, data, error = self.send("GET", path, None)
        reply = self.reply("get_capability", None, status, data, error)
        reply.probe = True
        problems = []
        if status != 404:
            problems.append(f"GET {path} answered HTTP {status}, expected 404")
        if reply.failure_code != "NOT_FOUND":
            problems.append(f"the body is {reply.describe()}, expected a Failure with code NOT_FOUND")
        elif errors := schema.core_errors("Failure", reply.message):
            problems.append(f"the Failure is not valid Core: {errors[0]}")
        runner.verdict("http-unknown-path", "protocol", RULE, problems, f"GET {path} answers 404 with NOT_FOUND")

        answered = [r for r in self.replies if r.status is not None]
        problems = [p for r in answered for p in r.binding_problems]
        runner.verdict(
            "http-status",
            "protocol",
            RULE,
            problems,
            f"all {len(answered)} answers had the HTTP status their message calls for",
            unobserved=None if answered else "no call was answered with an HTTP status",
        )

    def _check_doubles_accepted(self, runner: Runner, request: dict | None) -> None:
        """Every number but those the message format lists is read as the nearest double and not refused (basic,
        Message format): a body whose extension value holds each of DOUBLES is answered as without it."""
        check_id = "http-accepts-doubles"
        if not request:
            runner.not_tested(check_id, "protocol", RULE, "needs the capability's suggested selection")
            return
        status, data, error = self.send(
            "POST", "/v1/input-schema", _with_probe_value(request, f"[{', '.join(DOUBLES)}]")
        )
        reply = self.reply("get_input_schema", None, status, data, error)
        reply.probe = True
        self.replies.append(reply)
        problems = (
            []
            if reply.kind == "GetInputSchemaResult"
            else [f"for a body holding {', '.join(DOUBLES)}, the server answered {reply.describe()}"]
        )
        runner.verdict(check_id, "protocol", RULE, problems, f"a body holding {', '.join(DOUBLES)} was answered")


DOUBLES = ("0.1", "1e300", "9007199254740993.0", "3.141592653589793238462643383279", "1e-400")
"""Numbers a receiver reads as the nearest double and does not refuse (basic, Message format)."""


def _with_probe_value(request: dict, literal: str) -> bytes:
    """The request with an extension a server need not know, whose value is the JSON text `literal` as written."""
    probe = dict(request, extensions={"org.example/probe": {"version": "1.0.0", "required": False, "value": 0}})
    return json.dumps(probe).replace('"value": 0', f'"value": {literal}').encode()


def _with_duplicate_kind(request: dict) -> bytes:
    text = json.dumps(request)
    return text.replace('"kind": ', '"kind": "GetInputSchemaRequest", "kind": ', 1).encode()


def _with_nan(request: dict) -> bytes:
    probe = dict(request, extensions={"org.example/probe": {"version": "1.0.0", "required": False, "value": 0}})
    return json.dumps(probe).replace('"value": 0', '"value": NaN').encode()


def _with_lone_surrogate(request: dict) -> bytes:
    """The request with a string that escapes half a surrogate pair, `\\ud800`: valid JSON, but not I-JSON, whose
    strings are Unicode (basic, Message format; RFC 7493, section 2.1)."""
    probe = dict(request, extensions={"org.example/probe": {"version": "1.0.0", "required": False, "value": "x"}})
    return json.dumps(probe).replace('"value": "x"', '"value": "\\ud800"').encode()


def _closed(error: str) -> bool:
    """Whether a failed exchange is the server closing the connection, which RFC 9110 allows after a 413."""
    return any(name in error for name in ("BrokenPipeError", "ConnectionResetError", "ConnectionAbortedError"))


def _one_of(statuses: set[int]) -> str:
    return " or ".join(str(s) for s in sorted(statuses))
