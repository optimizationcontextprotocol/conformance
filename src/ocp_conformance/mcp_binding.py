"""The MCP binding (specification: basic/bindings/mcp, MCP), with the official MCP Python client.

The server runs as a stdio process the runner starts, or is reached by its endpoint's URL over MCP's Streamable HTTP
transport: the binding's tools and rules are the same on both, and which transport carries them is MCP's own
business. The client is asynchronous; it runs in a background event loop so that the runner stays a plain sequence
of calls.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx2
from anyio.from_thread import start_blocking_portal
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from . import schema
from .binding import USER_AGENT, Reply
from .common import extension_entry

if TYPE_CHECKING:
    from .runner import Runner

TOOLS = {
    "get_capability": "ocp_get_capability",
    "get_input_schema": "ocp_get_input_schema",
    "validate": "ocp_validate",
    "solve": "ocp_solve",
    "start_solve_job": "ocp_start_solve_job",
    "get_solve_job": "ocp_get_solve_job",
    "cancel_solve_job": "ocp_cancel_solve_job",
    "evaluate": "ocp_evaluate",
}
JOB_TOOLS = ("ocp_start_solve_job", "ocp_get_solve_job", "ocp_cancel_solve_job")
RULE = "basic/bindings/mcp"


# The start guide `ocp_context` belongs to the agent guidance extension; a server offers it when its capability
# lists the extension.
GUIDE_ID = "io.optimizationcontextprotocol/agent-guidance"
GUIDE_RULE = "extensions/agent-guidance"


def _guides(runner: Runner) -> bool:
    return extension_entry(runner.capability, GUIDE_ID) is not None


def _http_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=httpx2.Timeout(30.0, read=None))


class McpBinding:
    name = "MCP (stdio)"
    key = "mcp"
    sends_surrogates = False  # the MCP client writes UTF-8, which has none, and its session ends on one

    def __init__(self, command: list[str] | None = None, timeout: float = 120, *, url: str | None = None) -> None:
        """Start the server with `command` (stdio), or reach it at `url`, its Streamable HTTP endpoint."""
        if url is not None:
            if command is not None:
                raise ValueError("give a command or a URL, not both")
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"the MCP endpoint {url!r} is not an http or https URL")
            self.name = "MCP (Streamable HTTP)"
        elif not command:
            raise ValueError("the MCP server command is empty")
        self.timeout = timeout
        self.replies: list[Reply] = []
        self.tool_results = 0
        """How many operation calls came back with a tool result, which mcp-tool-results looks at."""
        self.tools: list[Any] | None = None
        self.tools_problem: str | None = None
        self._portal_cm = start_blocking_portal()
        self.portal = self._portal_cm.__enter__()
        params: Any
        self._http: httpx2.AsyncClient | None = None
        if url is not None:
            # Streamable HTTP, naming the runner in User-Agent so that a server's operator can tell its calls apart.
            # Each call waits up to `timeout` (the session's read timeout); the HTTP client has none of its own.
            self._http = self.portal.call(_http_client)
            params = streamable_http_client(url, http_client=self._http)
        else:
            assert command is not None
            params = StdioServerParameters(command=command[0], args=command[1:])
        self._client_cm = self.portal.wrap_async_context_manager(Client(params, read_timeout_seconds=timeout))
        try:
            self.client = self._client_cm.__enter__()
        except BaseException:
            self._close_http()
            self._portal_cm.__exit__(None, None, None)
            raise
        try:
            self.tools = list(self.portal.call(self._list_tools))
        except Exception as exc:  # reported by the mcp-tools check
            self.tools_problem = f"tools/list failed: {_describe(exc)}"

    async def _list_tools(self) -> list[Any]:
        found: list[Any] = []
        cursor = None
        while True:
            page = await self.client.list_tools(cursor=cursor)
            found += page.tools
            cursor = page.next_cursor
            if not cursor:
                return found

    def close(self) -> None:
        try:
            self._client_cm.__exit__(None, None, None)
        finally:
            try:
                self._close_http()
            finally:
                self._portal_cm.__exit__(None, None, None)

    def _close_http(self) -> None:
        if self._http is not None:
            self.portal.call(self._http.aclose)
            self._http = None

    @property
    def tool_names(self) -> set[str]:
        return {tool.name for tool in self.tools or []}

    def offers(self, operation: str) -> bool | None:
        return None if self.tools is None else TOOLS[operation] in self.tool_names

    def call_tool(self, name: str, arguments: dict | None) -> tuple[Any | None, str | None]:
        """(CallToolResult, None), or (None, why the call failed)."""
        try:
            return self.portal.call(self.client.call_tool, name, arguments), None
        except MCPError as exc:
            return None, f"JSON-RPC error {exc.error.code}: {exc.error.message}"
        except Exception as exc:
            return None, f"the MCP call failed: {_describe(exc)}"

    def call(self, operation: str, message: dict | None) -> Reply:
        arguments = (
            message
            if message is not None
            else {"protocolVersion": schema.PROTOCOL_VERSION, "kind": "GetCapabilityRequest"}
        )
        reply = self._call(operation, message, arguments)
        self.replies.append(reply)
        return reply

    def _call(self, operation: str, message: dict | None, arguments: dict) -> Reply:
        tool = TOOLS[operation]
        result, error = self.call_tool(tool, arguments)
        reply = Reply(operation, message)
        if result is None:
            reply.problem = f"{tool}: {error}"
        else:
            self.tool_results += 1
            reply.message, reply.problem, reply.binding_problems = _read_result(tool, result)
            if isinstance(result.structured_content, dict):
                reply.size = len(compact(result.structured_content))
        return reply

    def send_body(self, operation: str, body: bytes) -> Reply:
        reply = self._call(operation, None, json.loads(body))
        reply.probe = True
        self.replies.append(reply)
        return reply

    # Checks of the MCP binding only -------------------------------------------------------------------------------

    def binding_checks(self, runner: Runner) -> None:
        self._check_tools(runner)
        self._check_context(runner)
        self._check_unknown_tool(runner)
        problems = [p for r in self.replies for p in r.binding_problems]
        runner.verdict(
            "mcp-tool-results",
            "protocol",
            RULE,
            problems,
            f"all {self.tool_results} tool results carried a Core message as structured content, the same JSON as "
            "text, and is_error on every Failure",
            unobserved=None if self.tool_results else "no operation call came back with a tool result",
        )

    def _check_tools(self, runner: Runner) -> None:
        """The binding's tools are offered; which solve tools, the capability's jobSupport decides (checked by the
        capability check job-support)."""
        if self.tools is None:
            runner.verdict("mcp-tools", "protocol", RULE, [self.tools_problem or "tools/list failed"], "")
            return
        required = ["ocp_get_capability", "ocp_get_input_schema", "ocp_validate", "ocp_evaluate"]
        if _guides(runner):
            required.append("ocp_context")
        missing = [name for name in required if name not in self.tool_names]
        problems = [f"the server does not offer the tool {name}" for name in missing]
        runner.verdict("mcp-tools", "protocol", RULE, problems, f"offers {', '.join(required)}")

    def _check_context(self, runner: Runner) -> None:
        """`ocp_context()` returns the request guide: a JSON object with `capability` (a `GetCapabilityResult`),
        `inputSchema` (a `GetInputSchemaResult`), `solveRequestSchema` (a JSON Schema), `requestTemplate` (a
        `SolveRequest` whose input is left for the client) and `readingResults` (text) (extensions/agent-guidance)."""
        if not _guides(runner):
            runner.not_applicable(
                "mcp-context", "protocol", GUIDE_RULE, "the capability does not list the agent guidance extension"
            )
            return
        result, error = self.call_tool("ocp_context", {})
        if result is None:
            runner.verdict("mcp-context", "protocol", GUIDE_RULE, [f"ocp_context: {error}"], "")
            return
        problems = []
        if result.is_error:
            problems.append("ocp_context answered with is_error")
        guide = result.structured_content
        if not isinstance(guide, dict):
            problems.append("ocp_context's structured content is not an object")
        else:
            problems += _guide_problems(guide)
        runner.verdict(
            "mcp-context",
            "protocol",
            GUIDE_RULE,
            problems,
            "ocp_context returned a guide object",
        )

    def _check_unknown_tool(self, runner: Runner) -> None:
        """MCP binding: "A call to a tool the server does not offer returns a `Failure` with `NOT_FOUND`"."""
        result, error = self.call_tool("ocp_ext_probe_not_offered", {})
        problems = []
        if result is None:
            problems.append(f"an unknown tool was answered with {error}, expected a Failure NOT_FOUND")
        else:
            message, problem, _ = _read_result("ocp_ext_probe_not_offered", result)
            code = (message.get("error") or {}).get("code") if message and message.get("kind") == "Failure" else None
            if code != "NOT_FOUND":
                found = f"a Failure {code}" if code else (problem or f"a {(message or {}).get('kind')}")
                problems.append(f"an unknown tool was answered with {found}, expected a Failure NOT_FOUND")
        runner.verdict(
            "mcp-unknown-tool", "protocol", RULE, problems, "an unknown tool was answered with a Failure NOT_FOUND"
        )


def _read_result(tool: str, result: Any) -> tuple[dict | None, str | None, list[str]]:
    """(Core message, why there is none, binding problems) of a CallToolResult (MCP binding: "The
    structured_content of every operation tool MUST be a Core message ... The text content MUST be the same JSON,
    and a Core Failure MUST be returned with is_error=true")."""
    content = result.structured_content
    problems = []
    texts = [block.text for block in result.content or [] if getattr(block, "type", None) == "text"]
    if not isinstance(content, dict):
        return None, f"{tool}: the structured content is not a JSON object", [f"{tool}: no structured content"]
    try:
        message = schema.loads_strict(json.dumps(content))
    except schema.NotStrictJson as exc:
        return None, f"{tool}: the structured content is not strict JSON ({exc})", []
    parsed = []
    for text in texts:
        try:
            parsed.append(schema.loads_strict(text))
        except schema.NotStrictJson:
            parsed.append(None)
    if not any(p == message for p in parsed):
        problems.append(f"{tool}: the text content is not the same JSON as the structured content")
    if message.get("kind") == "Failure" and result.is_error is not True:
        problems.append(f"{tool}: a Failure without is_error=true")
    return message, None, problems


def compact(value: object) -> bytes:
    """A message as the MCP binding measures it: JSON without insignificant whitespace, in UTF-8."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _describe(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"


def _guide_problems(guide: dict) -> list[str]:
    """What the request guide lacks, field by field (extensions/agent-guidance)."""
    problems = []
    for name, kind in (("capability", "GetCapabilityResult"), ("inputSchema", "GetInputSchemaResult")):
        if name not in guide:
            problems.append(f"the guide has no {name}")
        elif errors := schema.core_errors(kind, guide[name]):
            problems.append(f"the guide's {name} is not a valid {kind}: {errors[0]}")
    if "solveRequestSchema" not in guide:
        problems.append("the guide has no solveRequestSchema")
    elif why := schema.is_valid_schema(guide["solveRequestSchema"]):
        problems.append(f"the guide's solveRequestSchema is not a JSON Schema: {why}")
    template = guide.get("requestTemplate")
    if not isinstance(template, dict):
        problems.append("the guide has no requestTemplate object")
    elif template.get("kind") != "SolveRequest":
        problems.append(f"the guide's requestTemplate is a {template.get('kind')}, not a SolveRequest")
    if not isinstance(guide.get("readingResults"), str):
        problems.append("the guide has no readingResults text")
    return problems
