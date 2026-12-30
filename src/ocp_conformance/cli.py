"""Command line: ocp-conformance (--http URL | --mcp-command "CMD ..." | --mcp-url URL) [--definition DIR ...]
[--json]"""

from __future__ import annotations

import argparse
import hashlib
import shlex
import sys
from pathlib import Path

from . import __version__, package
from .http_binding import HttpBinding
from .mcp_binding import McpBinding
from .runner import Runner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ocp-conformance",
        description="Check an OCP server against the specification, as a black box. Exit 0 only when every check "
        "passed or does not apply.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--http", metavar="URL", help="the server's base URL; /v1/capability is resolved against it")
    target.add_argument(
        "--mcp-command", metavar="CMD", help="the command that starts the server on stdio (MCP binding)"
    )
    target.add_argument(
        "--mcp-url",
        metavar="URL",
        help="the server's MCP endpoint over Streamable HTTP, such as https://ocp.example.org/mcp (MCP binding)",
    )
    parser.add_argument(
        "--definition",
        metavar="DIR",
        action="append",
        type=Path,
        default=[],
        help="a problem definition package folder; repeatable. The one the server serves runs the definition layers.",
    )
    parser.add_argument(
        "--artifact",
        metavar="FILE",
        type=Path,
        help="the exact artifact checked (a wheel, an image archive); its SHA-256 goes in the report",
    )
    parser.add_argument(
        "--time-limit-ms", type=int, help="time limit for each solve (default: 1000, within the budget)"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        help="seconds to wait for one call (default: 120 plus the time limit, so a long --time-limit-ms is waited for)",
    )
    parser.add_argument("--json", action="store_true", help="print the Conformance report as JSON")
    parser.add_argument(
        "--reference-documents-url",
        metavar="URL",
        help="an https document host for the document references checks, for a server that fetches only https: "
        "the runner PUTs each test document under it and reads back which ones were fetched (a registry provides "
        "one per check; see the README)",
    )
    args = parser.parse_args(argv)

    if args.timeout is None:  # a solve's time limit bounds its search only; checking and measuring come on top
        args.timeout = 120 + (args.time_limit_ms or 1000) / 1000
    if args.reference_documents_url and not args.reference_documents_url.startswith("https://"):
        parser.error("--reference-documents-url must be an https:// URL")
    try:
        packages = [package.load(folder) for folder in args.definition]
    except package.PackageError as exc:
        parser.error(str(exc))

    if args.http:
        binding = HttpBinding(args.http, timeout=args.timeout)
        target_name = args.http
    elif args.mcp_url:
        try:
            binding = McpBinding(url=args.mcp_url, timeout=args.timeout)
        except Exception as exc:
            print(f"ocp-conformance: could not reach the MCP server at {args.mcp_url}: {exc}", file=sys.stderr)
            return 2
        target_name = args.mcp_url
    else:
        command = shlex.split(args.mcp_command)
        try:
            binding = McpBinding(command, timeout=args.timeout)
        except Exception as exc:
            print(f"ocp-conformance: could not start the MCP server {args.mcp_command!r}: {exc}", file=sys.stderr)
            return 2
        target_name = args.mcp_command
    try:
        report = Runner(
            binding,
            target_name,
            packages,
            args.time_limit_ms,
            job_timeout=args.timeout,
            documents_url=args.reference_documents_url,
        ).run()
    finally:
        binding.close()

    if args.artifact:
        report.artifact = hashlib.sha256(args.artifact.read_bytes()).hexdigest()
    print(report.dumps() if args.json else report.to_text())
    return 0 if report.conforms else 1


if __name__ == "__main__":
    sys.exit(main())
