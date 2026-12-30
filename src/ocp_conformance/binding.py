"""What the runner needs from a binding: send one Core request for an operation, and get back what came back.

Each binding (`http_binding`, `mcp_binding`) also notes, on every reply, the rules of the binding the reply breaks,
and adds checks that only make sense for it.
"""

from __future__ import annotations

import platform
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from . import __version__

if TYPE_CHECKING:
    from .runner import Runner

USER_AGENT = f"ocp-conformance/{__version__} {platform.python_implementation()}/{platform.python_version()}"
"""Sent as `User-Agent` on every HTTP request (the HTTP binding, MCP over Streamable HTTP), so that a server's operator
can tell the runner's calls from other clients' (RFC 9110, "User-Agent")."""

OPERATIONS = (
    "get_capability",
    "get_input_schema",
    "validate",
    "solve",
    "start_solve_job",
    "get_solve_job",
    "cancel_solve_job",
    "evaluate",
)

# The message an operation answers with (basic, Messages by operation). A `Failure` is accepted from every
# operation: the tables list it for every operation that takes a request, and the error codes apply to every call.
RESULT_KIND = {
    "get_capability": "GetCapabilityResult",
    "get_input_schema": "GetInputSchemaResult",
    "validate": "ValidateResult",
    "solve": "SolveResult",
    "start_solve_job": "SolveJob",
    "get_solve_job": "SolveJob",
    "cancel_solve_job": "SolveJob",
    "evaluate": "EvaluateResult",
}


@dataclass
class Reply:
    operation: str
    request: dict | None
    message: dict | None = None
    """The Core message that came back, parsed as strict JSON; None when nothing usable came back."""
    problem: str | None = None
    """Why there is no message: the call failed, or the answer was not strict JSON."""
    binding_problems: list[str] = field(default_factory=list)
    """Rules of the binding this reply breaks, such as an HTTP status or an MCP `is_error` that does not fit."""
    unreachable: bool = False
    """No connection to the server could be made, so nothing was answered."""
    probe: bool = False
    """Sent on purpose in a form the binding forbids; its answer is judged by its own check only."""
    size: int | None = None
    """The answer's size in bytes, as the binding measures it (capability, Size limits)."""
    status: int | None = None
    """The HTTP status, over HTTP."""
    closed_while_sending: bool = False
    """Over HTTP: the server closed the connection while the request was being sent."""

    @property
    def kind(self) -> str | None:
        return self.message.get("kind") if isinstance(self.message, dict) else None

    @property
    def failure_code(self) -> str | None:
        if self.kind != "Failure":
            return None
        error = self.message.get("error") if self.message else None
        return error.get("code") if isinstance(error, dict) else None

    def describe(self) -> str:
        if self.message is None:
            return self.problem or "no answer"
        if self.kind == "Failure":
            return f"a Failure with code {self.failure_code}"
        return f"a {self.kind}"


class Binding(Protocol):
    name: str
    key: str
    """The binding's key in a capability's `sizeLimits`: `http` or `mcp`."""
    sends_surrogates: bool
    """Whether the runner can send a string with a lone surrogate over it."""
    replies: list[Reply]

    def send_body(self, operation: str, body: bytes) -> Reply:
        """Send a request whose size, as the binding measures it, is exactly `len(body)`: the HTTP body, or, over
        MCP, the tool call's arguments written as compact JSON. Recorded as a probe."""
        ...

    def call(self, operation: str, message: dict | None) -> Reply:
        """Send the Core request for `operation`. For get capability the binding may carry no body; for the job
        operations the message carries `jobId`."""
        ...

    def offers(self, operation: str) -> bool | None:
        """Whether the server offers the operation, when the binding can tell without calling it; else None."""
        ...

    def binding_checks(self, runner: Runner) -> None:
        """Run the checks that belong to this binding only."""
        ...

    def close(self) -> None: ...
