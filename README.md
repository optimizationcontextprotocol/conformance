# OCP conformance

A conformance runner for the [Optimization Context Protocol (OCP)](https://github.com/optimizationcontextprotocol/optimizationcontextprotocol).
It checks a running OCP server as a black box, over the HTTP binding or the MCP binding, and reports what it checked
as a Core `Conformance` message. It shares no code with any OCP SDK.

The checks follow the specification's conformance page, in its four layers:

| Layer | What is checked |
| --- | --- |
| Protocol | The capability; calls that must be refused (unknown fields, integers beyond 2^53-1, the wrong kind, duplicate selections at the second item, a required unknown extension, unsupported versions, a protocol version refused with every one the server speaks listed and never `draft`, a solve ID or a member name that holds a noncharacter or, over HTTP, a lone surrogate, each rank mistake of the selection page's table at its one path); solve jobs, the same request sent several times at once included; and, on every answer and every job's outcome, Core validity, echoed solve IDs, the served definition's digest, no extension the capability does not list, the applied selection (ranks and resolutions as sent), result contents (a conflict set names hard instances of the applied selection, once each; no bound above the combined objective; an optimality report's bound not above its objective, within a gap tolerance), every solve result's fingerprints, Failure messages and the binding's framing (over HTTP, bodies that are not I-JSON are refused: a repeated key, NaN, a lone surrogate, a noncharacter, `1e400`; and numbers such as `1e300` and `9007199254740993.0` are not) |
| Problem definition: input | Each input case of the served definition's package (the lock's combination cases included), sent to validate and compared with its expected answer |
| Problem definition: evaluation | Each evaluation case (the lock's combination cases included), sent to evaluate and compared within the definition's tolerances, each metric's and evaluation's `unit` with the one the definition declares; and the server's own plan for each case input, checked with the reference evaluator: a plan reported feasible keeps every rule and hard constraint, every reported number is the evaluator's, in the unit the definition declares, a solver-reported optimum's objective is the result's combined objective, no known feasible plan (a plan a case of the definition holds for the same input) refutes an `infeasible` or `optimal` claim, a bound or a conflict set, and evaluate agrees. The outcome of a job is judged the same way (`job-outcome/{case}`). A case input the server answers `infeasible` with a proof and no plan passes when a case states that input and selection admit no plan (`expected.infeasible`), fails when a known feasible plan or a refuted conflict set contradicts it, and is otherwise `NOT_TESTED` for that solve (the runner runs no full check of a proof); an `unknown` answer without a plan is `NOT_TESTED`, and so is the layer's plan check when no plan of the server's was measured at all |
| Capability | The served schemas and digest are the package's, and the served lock is the definition's lock, whose RFC 8785 SHA-256 is the served digest (null for a definition published without one), listed with the same lock in `problemDefinitions`; `combinedObjectiveForms` lists only forms the definition offers, and a selection is solved under each one listed; the declared schemas are standalone; declarations are the definition's or vendor-prefixed and defined; declared selections are accepted and undeclared ones refused; time limits outside `budget` are refused; the operations offered fit `jobSupport`; the binding in use is listed in `sizeLimits`, a request 1 KiB under its `maxRequestBytes` is read and one 1 KiB over is refused with `LIMIT_EXCEEDED` (413, null solve ID), and every answer of the run is within `maxResponseBytes`; each declared vendor data key, with a value its schema accepts and one it refuses, changes nothing while none of its readers is selected; for a server that lists the document references extension: when its `fetch` is declared, an input and a solution by reference answer as inline, a wrong digest or size gets `DOCUMENT_UNAVAILABLE`, and a size over `maxDocumentBytes` gets `LIMIT_EXCEEDED` unfetched; when its `solutions` is declared, a solution asked for by reference comes back in the declared scheme and matches its size and digest, and otherwise asking for one is refused with `INVALID_REQUEST` |

Every check names the rule it enforces (`rule:` and a link in each reason). A check that cannot run is
`NOT_TESTED`, which never counts as a pass; a check is `NOT_APPLICABLE` only when the server declared something
that makes it so, such as `jobSupport: forbidden` or a selection it does not offer. Whatever it expects, a case does
not apply when its selection needs a combined objective form the server does not list (a ranked case to a server
without `lexicographic`), or selects an objective or a constraint the definition has and the capability does not
declare, or a hardness the declaration does not support. Otherwise a case does not apply when the server does not
offer the rest of its selection or its input schema for the selection rejects the case's input, with two exceptions
(see below). A problem definition layer in which no case applies is `NOT_TESTED`, and its reason lists every case with
why it does not. Issues are compared by code, path and rule; a path exactly, except an error a JSON Schema validator
reports (`INVALID_DATA` in the input, `UNSUPPORTED_SELECTION` inside `parameters`, and the issues of an
`INVALID_REQUEST` failure for a message that breaks Core's schema, each `INVALID_DATA` with a JSON Pointer into the
message, such as a hard instance with a `rank` at `/constraints/{i}`), which matches when one path contains the other.
A failure's issues may be empty.

A definition assembled from a lock is checked by base and part. Each case of its package names the base or part it
belongs to, or the lock for one of the lock's combination cases (which select several parts at once: a weighted sum of
every part, a ranked selection, one instance ID in two parts). Each field of a response is judged under the name that
defines it, as `definedBy` in `definition.json` names it for each metric, objective and constraint, and every field
is compared under one name. Under the part's name, `evaluation-case/{case}` and `solve/{case}` hold a part's case to
its validity and issues, its instances' evaluations and the metrics the part defines; for a solve, also its plan
against the rules and the selected hard instances, its status and a conflict set. `{check}/base` holds it to the
metrics the base defines, the one an objective part optimizes included. `{check}/lock` holds it to the rest: the
combined objective, other parts' metrics and, for a solve, an optimum, `objectiveBound` and a proof's objective and
bound. A base's case has its own check and a `/lock` one; a combination case is judged whole under the lock. So a
server that computes the combined objective wrongly fails the lock and still passes the parts. Every such check
carries its name: `package` in the JSON report, the name beside the check in the text, and a block "By base and part"
counting each name's results.
The definition's digest is the SHA-256 of its lock's RFC 8785 form (computed by the runner's own `canonical` module),
and the package is refused when `lock.json` does not match it or a case names a part the lock does not pin. The
combination cases are read from `cases/`, as every case is; when the lock's documents are at hand, beside `lock.json`
at `documents/{digest}`, each combination case there must match the SHA-256 that names it and its copy in `cases/`,
and a package without them is read from `cases/` alone. A definition published
without a lock (0.1.x, 0.2.0)
keeps the SHA-256 of its `definition.json` bytes, is served with a null lock, and is reported as one.

Every solve result carries `provenance.fingerprints`, which `result-fingerprints` recomputes: the RFC 8785 SHA-256 of
the request's input (left to the reference checks when the input was sent by reference) and of the applied selection
as the result reports it, its objectives sorted by `id` and its instances by `instanceId` as UTF-16 code units (null
when none was applied); the definition's fingerprint is the result's `problemDefinition.digest`. Ranking is the
client's choice: the runner's own selections have no ranks, unless the server's `combinedObjectiveForms` lists
`lexicographic` alone, when every objective gets rank 1 and resolution 0 and every soft instance rank 1. A ranked
combined objective is a list, compared item by item within the `lexicographic` form's tolerance; a list the bucket
rule gives from raw values that each agree with the Evaluator's value of that metric (an objective's raw value is its
metric's) also agrees, since such a value may fall on either side of a bucket edge.

A certificate is checked by what its kind says must hold, not by the checker it names. A `conflict_set` must name hard
instances of the applied selection, each once (`result-contents`), and its `checker` carries an ID, a version and a
digest (Core schema); a plan a case of the definition holds for the input that keeps the rules and satisfies every
member as applied (any plan that keeps the rules, for an empty set) refutes it and fails the solve check. The runner
runs no full check of a proof, which the specification makes optional. Every certificate a result returns must be of
a kind the capability's `certificateKinds` lists (`certificate-kinds`; `solver_reported` is not a certificate and is
always allowed). A vendor's kind listed there must be carried by an extension the capability declares
(`certificate-kinds-carried`). The runner knows no extension that carries a kind, so that check fails a listed vendor
kind from a server that declares only extensions the runner knows, and is `NOT_TESTED` from one that declares any
other. A proof of a vendor's kind is checked only against the Core schema.

A case may state, in `expected.infeasible`, that its input and selection admit no plan. The solve check of that input
passes an `infeasible` answer, with or without a plan, its proof checked as any other. A plan that keeps the rules and
every hard instance refutes the case: it is judged as any plan, the server passes when its numbers agree, and the
reason names the case as refuted, a defect of the definition, not of the server.

The combined objective is minimized, so a bound is a lower bound. A result whose `combinedObjective` is below its
`objectiveBound` fails `result-contents`, and so does a solver's optimality report whose `bound` is above its
`objective`, or whose gap, `objective - bound`, is above both its `absoluteGapTolerance` and its
`relativeGapTolerance` times |`objective`|; each comparison allows the combined objective's agreement tolerance. Under
`lexicographic`, a list has one item per rank used, item i for the i-th distinct rank in increasing order (ranks 10 and
20 give two items); item i of a bound is held only against plans equal to the result's list on every earlier item, and
a bound may stop early; an optimality report holds item by item, and needs every rank bounded. A resolution is read as
the nearest double, and its buckets are computed exactly on that double.

Claims are also judged against known plans. For each case input it solves, the runner measures every case plan for
that input with the reference evaluator under the result's applied selection (a case's own expected numbers, which may
be for another selection, are never compared); a plan that keeps every rule and hard instance is a known feasible
plan. The solve check fails when one exists and the result is `infeasible`, beats the `objectiveBound` or an
optimality proof's `bound` by more than the agreement tolerance, or beats an `optimal` result's combined objective by
more than the proof's gap tolerances or the agreement tolerance, whichever allows more; the reason names the case and
both values.

A case's applied selection is sent as the request selection that means the same: a hard instance without its
weight, no `instanceId` when it equals the constraint's `id`, and no empty `parameters`. Two kinds of case apply even
where the server accepts fewer values than the definition: one that expects only issues of its selection
(`UNSUPPORTED_SELECTION`, and `DUPLICATE_ID` at a repeated objective or instance ID) or breaks the definition's
parameter schemas, and one that expects only `MISSING_REQUIRED_DATA`, whose expected missing fields do not count
against it. `INVALID_DATA` where the definition's input schema accepts the case's input, which a server whose input
schema accepts less reports, is not compared; this needs only the definition's input schema, so it holds when the
server refuses the case's selection.

The report also lists what lies outside the definition (`outsideDefinition`, and a block "Outside the definition" in
the text output): the server's own objectives, constraints and metrics and the vendor data keys it reads, declared by
the server and not checked. The list changes no outcome. A server that requires an input field the definition leaves
optional fails `input-schema-requires-no-more`.

## Run it

```sh
uv sync
uv run ocp-conformance --http http://127.0.0.1:8000 --definition path/to/problems/routing.vehicles/0.3.0
uv run ocp-conformance --mcp-command "my-server --stdio" --definition path/to/problems/routing.vehicles/0.3.0 --json
uv run ocp-conformance --mcp-url https://ocp.example.org/mcp --definition path/to/problems/routing.vehicles/0.3.0
```

- `--definition DIR` (repeatable) is a problem definition package folder. The one whose ID and version the server
  serves runs the problem definition layers; without it they are not tested. Its files must match their digests, and
  for a definition assembled from a lock, `lock.json` must match the definition's digest (the assembled package is
  what is read: `definition.json`, `lock.json`, `evaluator.py` and `cases/`, not the bases and parts). A
  run checks one served version: the one the capability describes by default when a package for it is given, else
  the first package given that the server serves, asking for its capability by name. To check another served
  version, run again with its package only.
- `--mcp-command` starts the server as a stdio process, one of the MCP binding's two transports, and talks to it with the official
  MCP Python client. `--mcp-url URL` reaches a running server at its endpoint over the other, MCP's Streamable HTTP,
  with the same client: the MCP binding's checks are the same, and the report names the binding
  `MCP (Streamable HTTP)`.
- `--artifact FILE` puts the SHA-256 of the exact artifact checked (a wheel, an image archive) in the report.
  Without it the report has no `artifact`: a check of a running server by its address never sees one.
- `--time-limit-ms` sets the time limit of each solve (default 1000 ms, within the server's `budget`); `--timeout`
  bounds each call and each job (default 120 s plus the time limit). Every HTTP request, MCP over Streamable HTTP
  included, carries `User-Agent: ocp-conformance/<version> ...`, so a server's operator can tell the runner's calls
  apart.
- `--json` prints the `Conformance` report. The exit code is 0 only when every check passed or does not apply.

The reference evaluator runs as its `command` in the package folder (for the published packages,
`python3 evaluator.py`), so that command must be on the path.

### Documents by reference

These checks run only for a server that lists the document references extension in its capability's
`extensions`; for any other server they are `NOT_APPLICABLE`. To give a server a document to fetch, the runner hosts it itself: over `http` on a loopback server it starts for the
run (127.0.0.1, a free port) when the `fetch.uriSchemes` of the capability's
document references extension entry lists `http`, or else as a
`file:` URI in a temporary folder when it lists `file`. For a server that fetches only `https`, give the runner an
https document host with `--reference-documents-url BASE`; without one the reference checks are `NOT_TESTED`. The
runner `PUT`s each test document at `BASE/<uuid>.json`, the server fetches it, `GET BASE` answers
`{"requested": [...]}` (the documents fetched so far, so the runner can tell one was never fetched) and `DELETE BASE`
clears them when the run ends. An OCP Registry provides such a host for every check it runs; for a run of your own,
start the server with a fetch policy that also allows `http` from loopback instead (a test setting). A solution returned by reference is
fetched by the runner over `file:`, `http:` or `https:`.

### Agent guidance

For a server on MCP that lists the
agent guidance extension, `mcp-context` checks the
start guide that its `ocp_context` tool returns. For any other server it is `NOT_APPLICABLE`.

### Solve progress

These checks run only for a server that lists the
solve progress extension in its capability's
`extensions`; for any other server they are `NOT_APPLICABLE`. The runner picks a valid input whose solve returns a
feasible plan (among the first six it can send), solves it without asking, asking without plans and, from a server
that declares `plans: true`, asking with plans, and asking for resources (extension version 0.3.0):

| Check | What it holds the server to |
| --- | --- |
| `progress-asked` | A report exactly when the solve asks for one |
| `progress-rules` | The report's form; `timeBasis: "server_reported"`; whole-millisecond times in order, within `searchMs`, which is within the time limit and within the call's wall-clock time by the runner's clock; incumbents' combined objectives never rise, each with its plan exactly when `plans` is true; the last incumbent is the plan returned, none without a feasible plan; bounds never fall, never above the plan returned's combined objective, ending at `objectiveBound`; ranked lists compared in lexicographic order, two bound lists on the ranks both have |
| `progress-plans-verified` | Every plan included keeps the rules and every hard instance, with the combined objective reported, as the reference evaluator measures it |
| `progress-declared` | The declarations' form (`plans`, `bounds`, `resources`, `seedParameter`, `threadsParameter`, `searchStart`); plans sent when declared and asked for; no bounds from a server that declares `bounds: false` |
| `progress-resources` | Resources exactly when asked, null exactly when the server declares `resources: false`; their form, `basis: "server_reported"`, and `cpuMs` no more than the reported logical cores can spend in `searchMs` and in the call's wall-clock time |
| `progress-parameters` | A named seed parameter is an integer solve parameter a client can set, and a solve that sets it reports that seed in `provenance.solveParameters`; a named threads parameter is an integer solve parameter, reported there too |

The times and resources themselves are the server's claims: the runner checks only that the report is consistent with
itself, the time limit and its own clock, never when a plan was found or what the server ran on.

## What a pass does not prove

The runner sees only what a server answers. It cannot see whether a solve searched longer than its time limit,
whether an `optimal` proof is mathematically sound (only that a solver's reported objective is the combined objective, that its bound and gap agree with it and its gap tolerances, and that no case plan beats it), whether a
conflict set is a true one (the runner runs no full check: a conflict set is refuted only by a case plan, and whether
it is `minimal` is not checked), whether a
refused request was solved anyway, whether job IDs or solution URIs can be guessed, or whether a solution by
reference is kept for the declared `retentionSeconds`. A done job's `retentionSeconds` it waits out only when that is
10 seconds or less; for a longer one `job-retention` is `NOT_APPLICABLE` and says so. MCP's client cannot send a lone
surrogate, so over MCP only a noncharacter is tried. A `unit` in the capability is not compared with the
definition's; one in a result is. It finds tracebacks in Failure messages by
their usual form, not every secret. A pass covers the cases in the package; the conformance page says a report is
not acceptance or a quality guarantee.

## Test servers

[`examples/servers/`](examples/servers/) holds a small `routing.vehicles` 0.3.0 server written without any OCP SDK
(`routing_vehicles.py`: first fit, measured by the reference evaluator; it serves the definition's lock and computes
its fingerprints with its own RFC 8785 serializer), carried over HTTP by the standard library
(`http_server.py`) and over MCP by the official MCP package (`mcp_server.py`):

```sh
python examples/servers/http_server.py --port 8000 [--fault NAME] [--jobs forbidden|optional|required]
python examples/servers/mcp_server.py [--fault NAME] [--jobs ...] [--streamable-http PORT]
```

Without a fault it conforms, with every `jobSupport`. Each fault breaks one rule and lists exactly the checks it must
fail, in `FAULTS` (`routing_vehicles.py`), `HTTP_FAULTS` and `MCP_FAULTS`; the tests run every fault over both
bindings (the MCP faults, and the faultless server, over stdio and Streamable HTTP) and require exactly those
failures. `NOT_TESTED_FAULTS` holds a server that needs more input than the
definition, so that no evaluation case applies and that layer is `NOT_TESTED`; it also fails `input-schema-requires-no-more`. The servers declare small size limits (256 KiB requests, 1 MiB
responses), fetch references over `http` from loopback (a test setting) and keep solutions by reference as `file:`
URIs; the variant `weighted-sum-only` lists only `weighted_sum` in `combinedObjectiveForms`, `hard-assignment-only`
supports `all_visits_assigned` hard only, `no-references` declares
neither, `https-only` fetches only `https` (checked against an https
document host in the tests), `short-retention` keeps a done job for 2 seconds, and `omits-binding-limits` leaves its
binding out of `sizeLimits`.

## Develop

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
```

The Core schema (`src/ocp_conformance/schemas/draft/core.schema.json`) and the definition packages (`problems/`)
are copies of the specification's assembled packages (with `lock.json` where the definition has one; the combination
cases are in `cases/` with the rest), made by
`uv run python scripts/sync_spec.py <spec checkout>`; `SPEC_SOURCE.json` names the checkout's commit. Never edit them by hand: `tests/test_spec_sync.py` checks them when the specification sits next to
this repository.

[DESIGN.md](DESIGN.md) gives the design practices, [SPEC_FEEDBACK.md](SPEC_FEEDBACK.md) the places where the
specification is unclear and what the runner does meanwhile, and [AGENTS.md](AGENTS.md) the rules for contributors.

## License

Code under the Apache License 2.0, documentation under CC-BY-4.0. See [LICENSE](LICENSE) and
[NOTICE](NOTICE).
