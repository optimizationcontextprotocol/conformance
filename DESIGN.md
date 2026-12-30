# Design

The principles and practices this runner follows, each with the reason for it.

## What the runner is

- **A black box tester.** It talks to a server only through a binding, as any client would. *A server is judged by
  what a client can observe, not by how it is built.*
- **No code shared with any SDK.** It imports nothing from an OCP SDK, and its test servers are written without
  one. *A check that shares code with what it checks shares its bugs.*
- **The specification decides.** Every check enforces a rule of the specification and names it (`rule:` in each
  reason, a page and section). Where the text is unclear, the runner accepts every reading the text permits, says
  so in a code comment and records it in `SPEC_FEEDBACK.md`. *A runner that invents rules makes servers diverge
  from the specification, not converge on it.*
- **The reference evaluator measures.** Numbers are judged by running the definition's evaluator, never by the
  runner's own arithmetic. *The specification says the evaluator is the definition; anything else is a second
  definition.*

## How checks run

- **Four layers, as the conformance page has them.** Protocol, problem definition input, problem definition
  evaluation and capability, in one module each (`protocol`, `definition`, `capability`). *A server can be right
  about the protocol and wrong about a problem's numbers; the report keeps them apart.*
- **Never stop early.** Every check runs whatever failed before it; one that cannot run is `NOT_TESTED` with the
  reason. *One fault must not hide others, and an unrun check must not look like a pass.*
- **`NOT_TESTED` is never a pass.** The exit code is 0 only when every check is `PASS` or `NOT_APPLICABLE`.
  *A report that passes what it did not test is a false claim.*
- **A check passes only on evidence it saw.** A check whose evidence could not be observed (a document host that
  cannot tell what was fetched, no answer of the sort it looks at, a solve with no plan to measure, an inline answer
  that is itself a Failure) is `NOT_TESTED` with what was missing, never a pass by default.
  *An empty list of problems is not a pass when nothing was looked at.*
- **`NOT_APPLICABLE` only with a reason the server declared.** A job check for a server whose `jobSupport` is
  `forbidden`, or a case whose selection the server does not offer (a form, an objective or constraint, or a hardness
  it does not declare). A solve the server answers `infeasible` with a proof and no plan, which nothing refutes or
  confirms, is `NOT_TESTED`. *Declaring is how a server narrows what it is held to; nothing else is.*
- **Rules every answer keeps are checked on every answer.** Core validity, echoed solve IDs, applied selections,
  result contents, Failure messages and binding framing are checked over all the calls of a run. *Checking them on
  one chosen call would miss the call that breaks them.*
- **Probes sent in a form the binding forbids are judged by their own check only.** *A probe's answer is not a
  normal answer and must not fail checks it was not sent for.*

## Inputs and outputs

- **Definition packages are read, checked against their digests, and matched to the served definition by ID and
  version.** *The served digest is what ties a server to a package; the runner must hold the same bytes.* For a
  definition assembled from a lock, the runner reads the assembled package and its `lock.json`, and the digest is the
  SHA-256 of the lock's RFC 8785 form, computed by the runner's own `canonical` module, as are the fingerprints it
  recomputes. *Canonical JSON is part of the protocol, so the runner implements it from RFC 8785 rather than borrowing
  an implementation a server may share.*
- **Results are reported by base and part.** Each check that ran a case names the base, part or lock whose fields
  it compared: the case's own check its base's or part's fields, `/base` the base's metrics, `/lock` the combined
  objective and the rest. Which base or part defines each metric and constraint is read from its `definedBy` in
  `definition.json`. *A definition is assembled from parts that different authors own; a report must show which
  part a server gets wrong, and a combined objective computed wrongly must fail the lock, not every part whose case
  shows it.*
- **Requests are built from the server's capability and the package's cases,** in the shortest form with the same
  meaning. *A server's selection schema may accept only that form, and the meaning is what is tested.*
- **Documents by reference are hosted by the runner itself,** over `http` on loopback or as `file:` URIs, and only
  for the run. *Only a document the runner controls shows whether a server checks size and digest, and whether it
  fetched at all; it cannot host `https`, so those checks are then `NOT_TESTED`, never passed.*
- **The report is a Core `Conformance` message,** validated before it is printed, with a readable text summary
  beside it. *Machines and people read the same result; an invalid report is a runner bug and must not ship.*
- **Strict JSON in both directions.** Duplicate keys, NaN, an integer literal beyond 2^53-1, a number whose nearest
  double is infinite, a surrogate or noncharacter in a string, and text that is not UTF-8 in an answer fail it.
  *The message format forbids them for every receiver, the runner included.*

## Tests

- **Test both directions.** The test servers conform without a fault, and each fault in `FAULTS` breaks one rule
  and lists exactly the checks that must fail; the tests require that set, no more and no fewer, over HTTP and
  over MCP. *A check that never fails proves nothing, and a fault that fails unrelated checks shows the checks
  overlap.*
- **Copied specification files are never edited.** `scripts/sync_spec.py` copies the Core schema and the definition
  packages and checks them; a test runs the check when the specification sits next to this repository, and CI runs
  it weekly. *A hand-edited copy is a fork of the specification.*

## Code

- **Small modules with one job each:** a binding per transport, one module per layer, comparison, packages, report,
  CLI. *Outside engineers read this first; each file should be readable on its own.*
- **Standard library where it is enough:** `http.client` for HTTP, `subprocess` for the evaluator. Dependencies are
  `jsonschema`, the official `mcp` client and `anyio`. *Fewer dependencies, fewer surprises for people who run it.*
- **Plain synchronous checks.** The asynchronous MCP client runs in a background event loop behind the same
  `call(operation, message)` as HTTP. *The checks read as a sequence of calls, whatever the binding.*
