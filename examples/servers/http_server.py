"""The routing.vehicles test server over the HTTP binding, on the Python standard library.

    python examples/servers/http_server.py [--port 8000] [--fault NAME] [--jobs forbidden|optional|required]

It listens on loopback only. Its own faults (HTTP_FAULTS) break a rule of the HTTP binding; the others are in
routing_vehicles.FAULTS.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from routing_vehicles import (
    FAULTS,
    MAX_SAFE_INTEGER,
    NOT_TESTED_FAULTS,
    PROTOCOL_VERSION,
    UNLISTED_FAULTS,
    VARIANTS,
    RoutingServer,
    not_unicode,
)

INVALID_TEXT = {"rejects-invalid-solve-id-text", "rejects-invalid-member-name"}
HTTP_FAULTS: dict[str, set[str]] = {
    "failures-with-200": {"http-status"},
    "accepts-duplicate-keys": {"http-rejects-duplicate-keys"},
    "accepts-nonfinite-numbers": {"http-rejects-nonfinite-numbers"},
    "accepts-lone-surrogate": {"http-rejects-lone-surrogate", *INVALID_TEXT},
    "accepts-noncharacter": {"http-rejects-noncharacter", *INVALID_TEXT},
    "accepts-overflowing-number": {"http-rejects-overflowing-number"},
    # Refuses every number of magnitude 2^53 or more, though only an integer literal beyond 2^53-1 breaks the rule.
    "refuses-large-double": {"http-accepts-doubles"},
    "plain-text-404": {"http-unknown-path"},
}
STATUS = {
    "INVALID_REQUEST": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "VERSION_MISMATCH": 422,
    "UNSUPPORTED_EXTENSION": 422,
    "SOLVE_ID_CONFLICT": 422,
    "EXECUTION_ERROR": 500,
    "DEADLINE_EXCEEDED": 504,
}
ROUTES = [
    ("GET", re.compile(r"^/v1/capability$"), "get_capability"),
    ("POST", re.compile(r"^/v1/input-schema$"), "get_input_schema"),
    ("POST", re.compile(r"^/v1/validate$"), "validate"),
    ("POST", re.compile(r"^/v1/solve$"), "solve"),
    ("POST", re.compile(r"^/v1/solve-jobs$"), "start_solve_job"),
    ("GET", re.compile(r"^/v1/solve-jobs/(?P<job>[^/]+)$"), "get_solve_job"),
    ("POST", re.compile(r"^/v1/solve-jobs/(?P<job>[^/]+)/cancel$"), "cancel_solve_job"),
    ("POST", re.compile(r"^/v1/evaluate$"), "evaluate"),
]
MAX_DRAIN = 16 * 1024 * 1024


class NotJson(ValueError):
    pass


def parse(body: bytes, fault: str | None) -> Any:
    def pairs(items: list[tuple[str, Any]]) -> dict:
        if fault != "accepts-duplicate-keys" and len({k for k, _ in items}) != len(items):
            raise NotJson("a key is repeated")
        return dict(items)

    def constant(name: str) -> Any:
        if fault == "accepts-nonfinite-numbers":
            return float(name.replace("Infinity", "inf"))
        raise NotJson(f"{name} is not JSON")

    def integer(text: str) -> int:
        if abs(int(text)) > MAX_SAFE_INTEGER and fault != "accepts-large-integer":
            raise NotJson("an integer is beyond 2^53-1")
        return int(text)

    def number(text: str) -> float:
        value = float(text)
        if math.isinf(value) and fault != "accepts-overflowing-number":
            raise NotJson(f"the number {text}'s nearest double is infinite")
        if fault == "refuses-large-double" and abs(value) > MAX_SAFE_INTEGER:
            raise NotJson(f"the number {text} is beyond 2^53-1")
        return value

    try:
        value = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_constant=constant,
            parse_int=integer,
            parse_float=number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NotJson(str(exc)) from exc
    if why := not_unicode(value, fault):
        raise NotJson(why)
    return value


class _HttpServer(ThreadingHTTPServer):
    # Connections that may wait to be accepted. The standard library's 5 is fewer than job-repeat-at-once opens: beyond
    # it, macOS resets the connection and Linux makes the client wait a second or more and try again.
    request_queue_size = 128


def make_server(fault: str | None = None, port: int = 0, jobs: str = "optional") -> ThreadingHTTPServer:
    if fault is not None and fault not in {*FAULTS, *NOT_TESTED_FAULTS, *VARIANTS, *UNLISTED_FAULTS, *HTTP_FAULTS}:
        raise ValueError(f"unknown fault {fault}")
    ocp = RoutingServer(None if fault in HTTP_FAULTS else fault, jobs, "http")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # requests are not logged: bodies may be confidential
            pass

        def answer(self, status: int, document: dict | str) -> None:
            if isinstance(document, dict):
                limited = ocp.response_limited(document)
                if limited is not document:  # an answer over the response limit: LIMIT_EXCEEDED with HTTP 200
                    document, status = limited, 200
            body = (document if isinstance(document, str) else json.dumps(document, separators=(",", ":"))).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain" if isinstance(document, str) else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def status_of(self, operation: str, document: dict) -> int:
            if document["kind"] == "Failure":
                if fault == "failures-with-200":
                    return 200
                error = document["error"]
                if error["code"] == "LIMIT_EXCEEDED":  # calls or jobs over time; an answer or a document too large
                    return 429 if error["retryable"] else 500 if "answer" in error["message"] else 413
                return STATUS.get(error["code"], 422)
            return 202 if operation == "start_solve_job" and document["kind"] == "SolveJob" else 200

        def route(self, method: str) -> None:
            if self.headers.get("Origin"):
                self.answer(403, ocp.failure(None, "FORBIDDEN", "Requests from a browser origin are not allowed"))
                return
            path = self.path.split("?", 1)[0]
            routed = next(
                (
                    (found, operation)
                    for verb, pattern, operation in ROUTES
                    if verb == method and (found := pattern.match(path))
                ),
                None,
            )
            if routed is None:
                if fault == "plain-text-404":
                    self.answer(404, "not found")
                else:
                    self.answer(404, ocp.failure(None, "NOT_FOUND", "This server does not offer that path"))
                return
            found, operation = routed
            length = int(self.headers.get("Content-Length") or 0)
            if (too_large := ocp.request_too_large(length)) is not None:
                # Unread, so the solve ID is unknown (http-mcp, Size limits). The body is read and dropped, up to a
                # bound, so that the client receives the 413 instead of a closed connection.
                self.close_connection = True
                if length <= MAX_DRAIN:
                    self.rfile.read(length)
                self.answer(413, too_large)
                return
            body = self.rfile.read(length)
            if operation == "get_capability":
                message: Any = {"protocolVersion": PROTOCOL_VERSION, "kind": "GetCapabilityRequest"}
                query = parse_qs(urlsplit(self.path).query)
                if "problemDefinition" in query:  # http-mcp, HTTP: a capability of a named version
                    message["problemDefinition"] = {
                        "id": query["problemDefinition"][0],
                        "version": query.get("version", [""])[0],
                    }
            elif "job" in found.groupdict():
                kind = "GetJobRequest" if operation == "get_solve_job" else "CancelJobRequest"
                message = {"protocolVersion": PROTOCOL_VERSION, "kind": kind, "jobId": found["job"]}
            else:
                try:
                    message = parse(body, fault)
                except NotJson as exc:
                    document = ocp.failure(None, "INVALID_REQUEST", f"The body is not JSON as OCP allows it: {exc}")
                    self.answer(self.status_of(operation, document), document)
                    return
            document = ocp.handle(operation, message)
            self.answer(self.status_of(operation, document), document)

        def do_GET(self) -> None:  # noqa: N802
            self.route("GET")

        def do_POST(self) -> None:  # noqa: N802
            self.route("POST")

    return _HttpServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--fault", choices=sorted({*FAULTS, *NOT_TESTED_FAULTS, *VARIANTS, *UNLISTED_FAULTS, *HTTP_FAULTS})
    )
    parser.add_argument("--jobs", choices=("forbidden", "optional", "required"), default="optional")
    args = parser.parse_args()
    server = make_server(args.fault, args.port, args.jobs)
    print(f"routing.vehicles test server on http://127.0.0.1:{server.server_address[1]}")
    server.serve_forever()
