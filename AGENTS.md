# Agent rules

Rules for AI coding agents (and humans) working in this repository. `CLAUDE.md` imports this file.

## Layout

| Path | What | Edit by hand? |
| --- | --- | --- |
| `src/ocp_conformance/` | The runner: `runner` (shared state and order), one module per layer (`protocol`, `capability`, `definition`), one per binding (`http_binding`, `mcp_binding`), `compare`, `package`, `limits`, `progress` (solve progress), `canonical` (RFC 8785), `report`, `cli` | yes |
| `src/ocp_conformance/schemas/draft/core.schema.json` | Copy of the specification's Core schema | **no**: `scripts/sync_spec.py` |
| `problems/` | Copies of the specification's assembled problem definition packages (`definition.json`, its Evaluator and cases, the lock's combination cases included) and, for a definition with a lock, `lock.json` | **no**: `scripts/sync_spec.py` |
| `examples/servers/` | Test servers for `routing.vehicles` (no OCP SDK): one core, an HTTP and an MCP binding, with their faults | yes |
| `tests/` | Runner tests against the test servers, and unit tests | yes |

## Rules

- **The specification defines the checks; this repository implements them.** Every check enforces a rule of the
  specification and names it (page and section). A check with no rule behind it does not belong here.
- **Black box, no shared code.** Never import an OCP SDK, in the runner or in the test servers.
- **Test both directions.** A new check needs a fault in a test server's `FAULTS`, `HTTP_FAULTS` or `MCP_FAULTS`
  that fails it, listing exactly the checks it must fail (a rule that makes checks `NOT_TESTED` gets an entry in
  `NOT_TESTED_FAULTS` instead, listing exactly those). The faultless server must keep conforming with every
  `jobSupport`. Each fault breaks exactly one rule.
- **Record specification gaps.** Where the specification is unclear, implement what every reading permits, mark it
  in a code comment, and add an entry to [SPEC_FEEDBACK.md](SPEC_FEEDBACK.md) with page, line, quote and suggested
  wording.
- **Never stop early.** Every check runs. One that cannot run is `NOT_TESTED` (never a pass); `NOT_APPLICABLE`
  only when the server declared what makes it so.
- **Never edit the copied specification files.** Run `scripts/sync_spec.py` against a specification checkout.
- **No company names; open-source dependencies only.**
- **Which branch:** `main` is the last release and its fixes; `draft` is the next release. Before you edit, ask
  whether a server that passes the last released runner would still pass, unchanged. Yes: `main`. No, or not sure:
  `draft`. Tell the maintainer the answer first. The specification's `AGENTS.md` has the examples. Until the tag
  `2026-12-31` exists there, all work is on `main`.
- **Git:** commit to that branch with explicit paths, conventional commit messages and a sign-off (`git commit -s`), then
  push it after the checks below pass.

## Checks before you say "done"

```sh
uv run pytest
uv run ruff check && uv run ruff format --check
uvx pre-commit@4.7.0 run --all-files
```
