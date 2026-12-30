"""The routing.vehicles test server over the MCP binding, on the official MCP Python package: a stdio process, or
over Streamable HTTP on 127.0.0.1:PORT at /mcp.

    python examples/servers/mcp_server.py [--fault NAME] [--jobs forbidden|optional|required] [--streamable-http PORT]

Each operation is a tool whose arguments are the Core request and whose structured content is the Core answer, with
the same JSON as text and is_error on a Failure. Its own faults (MCP_FAULTS) break a rule of the MCP binding; the
others are in routing_vehicles.FAULTS.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

import anyio
import mcp_types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from routing_vehicles import (
    CORE,
    FAULTS,
    NOT_TESTED_FAULTS,
    PROTOCOL_VERSION,
    REFERENCE,
    UNLISTED_FAULTS,
    VARIANTS,
    RoutingServer,
    compact,
    not_unicode,
)

CORE_ID = CORE["$id"]

MCP_FAULTS: dict[str, set[str]] = {
    "text-differs": {"mcp-tool-results"},
    "failure-without-is-error": {"mcp-tool-results"},
    "no-context-tool": {"mcp-tools", "mcp-context"},
    "context-without-template": {"mcp-context"},
}
TOOLS = {
    "ocp_get_capability": "get_capability",
    "ocp_get_input_schema": "get_input_schema",
    "ocp_validate": "validate",
    "ocp_solve": "solve",
    "ocp_start_solve_job": "start_solve_job",
    "ocp_get_solve_job": "get_solve_job",
    "ocp_cancel_solve_job": "cancel_solve_job",
    "ocp_evaluate": "evaluate",
}


def make_server(fault: str | None = None, jobs: str = "optional") -> Server[Any]:
    if fault is not None and fault not in {*FAULTS, *NOT_TESTED_FAULTS, *VARIANTS, *UNLISTED_FAULTS, *MCP_FAULTS}:
        raise ValueError(f"unknown fault {fault}")
    ocp = RoutingServer(None if fault in MCP_FAULTS else fault, jobs, "mcp")
    offered = [name for name, operation in TOOLS.items() if ocp.offers(operation)]
    if fault != "no-context-tool":
        offered.append("ocp_context")
    tools = [
        types.Tool(
            name=name,
            description=f"OCP: {name.removeprefix('ocp_').replace('_', ' ')}",
            input_schema={"type": "object"},
        )
        for name in offered
    ]

    def result(document: dict) -> types.CallToolResult:
        document = ocp.response_limited(document)
        failure = document.get("kind") == "Failure"
        text = json.dumps(document)
        if fault == "text-differs":
            text = json.dumps(document | {"kind": "Something"})
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content=document,
            is_error=failure and fault != "failure-without-is-error",
        )

    def context() -> dict:
        capability = ocp.handle("get_capability", {"protocolVersion": PROTOCOL_VERSION, "kind": "GetCapabilityRequest"})
        suggested = capability["suggestedSelection"]
        schema = ocp.handle(
            "get_input_schema",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "kind": "GetInputSchemaRequest",
                "problemDefinition": dict(REFERENCE),
                **suggested,
            },
        )
        guide = {
            "capability": capability,
            "inputSchema": schema,
            "solveRequestSchema": {"$ref": f"{CORE_ID}#/$defs/SolveRequest"},
            "requestTemplate": {
                "protocolVersion": PROTOCOL_VERSION,
                "kind": "SolveRequest",
                "solveId": "<a new UUID>",
                "problemDefinition": dict(REFERENCE),
                "input": {},
                **suggested,
                "solveParameters": {},
                "budget": {"timeLimitMs": 1000},
            },
            "readingResults": "Read status, termination and proof together; a Failure means the call itself failed.",
        }
        if fault == "context-without-template":
            del guide["requestTemplate"]
        return guide

    async def list_tools(_ctx: ServerRequestContext[Any], _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(_ctx: ServerRequestContext[Any], params: types.CallToolRequestParams) -> types.CallToolResult:
        if params.name == "ocp_context" and fault != "no-context-tool":
            guide = context()
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(guide))], structured_content=guide
            )
        if params.name not in offered:
            return result(ocp.failure(None, "NOT_FOUND", f"This server does not offer the tool {params.name}"))
        arguments = dict(params.arguments or {})
        # A request's size over MCP is its arguments as compact JSON (capability, Size limits); one over the limit is
        # not read.
        if (too_large := ocp.request_too_large(len(compact(arguments)))) is not None:
            return result(too_large)
        if why := not_unicode(arguments, fault):
            return result(ocp.failure(None, "INVALID_REQUEST", f"The arguments are not JSON as OCP allows it: {why}"))
        document = await anyio.to_thread.run_sync(ocp.handle, TOOLS[params.name], arguments)
        return result(document)

    return Server("routing-vehicles-test-server", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(server: Server[Any]) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def streamable_http_app(server: Server[Any]) -> Any:
    """The server as an ASGI app over Streamable HTTP at /mcp: stateless, JSON answers, loopback Hosts only."""
    return server.streamable_http_app(stateless_http=True, json_response=True, host="127.0.0.1")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--fault", choices=sorted({*FAULTS, *NOT_TESTED_FAULTS, *VARIANTS, *UNLISTED_FAULTS, *MCP_FAULTS})
    )
    parser.add_argument("--jobs", choices=("forbidden", "optional", "required"), default="optional")
    parser.add_argument("--streamable-http", type=int, metavar="PORT", help="serve Streamable HTTP, not stdio")
    args = parser.parse_args()
    if args.streamable_http is None:
        anyio.run(serve, make_server(args.fault, args.jobs))
    else:
        import uvicorn  # a dependency of the mcp package

        app = streamable_http_app(make_server(args.fault, args.jobs))
        uvicorn.run(app, host="127.0.0.1", port=args.streamable_http, log_level="warning")
