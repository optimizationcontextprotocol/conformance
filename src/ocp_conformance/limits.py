"""Capability layer: size limits (specification: server/capability, Size limits) and, for a server that lists it, the
document references extension (extensions/document-references).

A server declares the largest request and response it handles on each network binding it serves. A server that lists
the document references extension also declares which URI schemes it fetches documents from, and whether it returns
solutions by reference. These checks hold it to what it declares; the reference checks are NOT_APPLICABLE for a server
that does not list the extension.
To give the server a document to fetch, the runner hosts one itself: over `http` on a loopback server it starts, or
as a `file:` URI in a temporary folder. For a server that fetches only `https`, it needs an https document host it is
given (`--reference-documents-url`, `RemoteDocuments`); without one those checks are NOT_TESTED, never passed.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import tempfile
import threading
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from . import schema
from .binding import Reply
from .common import CAPABILITY, EVALUATION, NEEDS_INPUT
from .common import extension_entry as _entry
from .compare import issue_key, within
from .package import as_request_selection

if TYPE_CHECKING:
    from .runner import Runner

SIZE_RULE = "server/capability#size-limits"
FETCH_RULE = "/extensions/document-references#fetching-a-reference"
SOLUTION_RULE = "/extensions/document-references#solutions-by-reference"
EXTENSION = "io.optimizationcontextprotocol/document-references"
EXTENSION_VERSION = "0.1.0"
SOLUTION_CHECKS = ("solution-by-reference", "solution-by-reference-refused")
MARGIN = 1024
"""How far below and above the declared request limit the two probes are, so that a server measuring MCP arguments
with a slightly different JSON writer still sees one under and one over."""
MAX_SAFE_INTEGER = 2**53 - 1
FETCH_CHECKS = (
    "reference-input",
    "reference-digest-checked",
    "reference-size-checked",
    "reference-size-limit",
    "reference-evaluate-solution",
)


def compact(value: Any) -> bytes:
    """A document as the runner writes it: JSON without insignificant whitespace, in UTF-8."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def is_reference(value: Any) -> bool:
    """Whether a value has the extension's DocumentReference shape: {uri, digest: {sha256}, size, mediaType}."""
    if not isinstance(value, dict) or set(value) != {"uri", "digest", "size", "mediaType"}:
        return False
    digest, size = value["digest"], value["size"]
    return (
        isinstance(value["uri"], str)
        and isinstance(digest, dict)
        and set(digest) == {"sha256"}
        and isinstance(digest["sha256"], str)
        and len(digest["sha256"]) == 64
        and isinstance(size, int)
        and not isinstance(size, bool)
        and size >= 1
        and value["mediaType"] == "application/json"
    )


def extension_entry(message: dict | None) -> dict | None:
    """The message's document references entry, if it lists one."""
    return _entry(message, EXTENSION)


def by_reference(message: dict | None) -> list[str]:
    """The fields a message's entry names as references."""
    value = (extension_entry(message) or {}).get("value")
    names = value.get("byReference") if isinstance(value, dict) else None
    return names if isinstance(names, list) else []


def with_references(request: dict, fields: list[str] = (), solution_by_reference: bool = False, **replace: Any) -> dict:
    """The request with `replace` applied and the extension listed, required: `fields` sent by reference, and the
    solution asked for by reference (extensions/document-references, Using it in a request)."""
    value: dict[str, Any] = {"byReference": list(fields)}
    if solution_by_reference:
        value["solutionByReference"] = True
    entry = {"version": EXTENSION_VERSION, "required": True, "value": value}
    return request | replace | {"extensions": {EXTENSION: entry}}


def describe(document: bytes, uri: str, **change: Any) -> dict:
    """A DocumentReference to `document` at `uri`, with any field changed."""
    reference = {
        "uri": uri,
        "digest": {"sha256": hashlib.sha256(document).hexdigest()},
        "size": len(document),
        "mediaType": "application/json",
    }
    return reference | change


# Size limits ----------------------------------------------------------------------------------------------------------


def binding_limits(r: Runner) -> dict | None:
    limits = (r.capability or {}).get("sizeLimits") or {}
    found = limits.get(r.binding.key)
    return found if isinstance(found, dict) else None


def check_size_limits(r: Runner) -> None:
    """The binding in use is listed, a request just within its request limit is read, and one just over it is
    refused, unread, with LIMIT_EXCEEDED."""
    limits = binding_limits(r)
    problems = [] if limits else [f"sizeLimits does not list the binding in use, {r.binding.key}"]
    r.verdict(
        "size-limits-declared",
        CAPABILITY,
        SIZE_RULE,
        problems,
        f"sizeLimits lists {r.binding.key}: {json.dumps(limits)}",
    )
    if not limits:
        r.not_tested("request-size-limit", CAPABILITY, SIZE_RULE, f"sizeLimits does not list {r.binding.key}")
        return
    maximum = limits["maxRequestBytes"]
    base = r.selection_request()
    under = r.binding.send_body("get_input_schema", padded(base, maximum - MARGIN))
    over = r.binding.send_body("get_input_schema", padded(base, maximum + MARGIN))
    problems = []
    if under.failure_code == "LIMIT_EXCEEDED" or under.message is None:
        problems.append(
            f"a request of {maximum - MARGIN} bytes, within the limit of {maximum}, answered {under.describe()}; "
            "a server reads every request within its limit"
        )
    refused = over.failure_code == "LIMIT_EXCEEDED"
    closed = over.closed_while_sending and r.binding.key == "http"  # RFC 9110 allows closing after a 413
    if not refused and not closed:
        problems.append(
            f"a request of {maximum + MARGIN} bytes, over the limit of {maximum}, answered {over.describe()}, "
            "expected a Failure LIMIT_EXCEEDED"
        )
    if refused and over.message.get("solveId") is not None:
        problems.append("the LIMIT_EXCEEDED for an unread request carries a solveId; it is null")
    if refused and over.status is not None and over.status != 413:
        problems.append(f"the LIMIT_EXCEEDED for an oversize request came with HTTP {over.status}, expected 413")
    r.verdict(
        "request-size-limit",
        CAPABILITY,
        SIZE_RULE,
        problems,
        f"a request of {maximum - MARGIN} bytes was read and one of {maximum + MARGIN} bytes was refused with "
        + ("LIMIT_EXCEEDED" if refused else "a closed connection"),
    )


def padded(request: dict, size: int) -> bytes:
    """`request` with one unknown top-level field of ASCII padding, `size` bytes long as compact JSON. The field
    keeps the request from being solved; the server must still read it and answer INVALID_REQUEST."""
    empty = compact(request | {"padding": ""})
    return compact(request | {"padding": "x" * max(0, size - len(empty))})


def check_response_sizes(r: Runner) -> None:
    """Every answer the run received is within the binding's declared response limit."""
    limits = binding_limits(r)
    if not limits:
        r.not_tested("response-size-limit", CAPABILITY, SIZE_RULE, f"sizeLimits does not list {r.binding.key}")
        return
    maximum = limits["maxResponseBytes"]
    sized = [x for x in r.binding.replies if x.size is not None]
    problems = [
        f"{x.operation} answered {x.size} bytes, over the declared maxResponseBytes of {maximum}"
        for x in sized
        if x.size > maximum
    ]
    largest = max((x.size for x in sized), default=0)
    r.verdict(
        "response-size-limit",
        CAPABILITY,
        SIZE_RULE,
        problems,
        f"all {len(sized)} answers were within {maximum} bytes (the largest was {largest})",
        unobserved=None if sized else "no answer of the run had a size the runner could measure",
    )


# Hosting documents for the server to fetch ---------------------------------------------------------------------------


class DocumentHost:
    """Documents the server can fetch: over `http` from a loopback server, or as `file:` URIs. Records which paths
    were requested, so that a check can tell a reference was never fetched."""

    def __init__(self, scheme: str) -> None:
        self.scheme = scheme
        self.documents: dict[str, bytes] = {}
        self.requested: list[str] = []
        self.httpd: ThreadingHTTPServer | None = None
        self.folder: tempfile.TemporaryDirectory | None = None
        if scheme == "http":
            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
            self.httpd.daemon_threads = True
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        else:
            self.folder = tempfile.TemporaryDirectory(prefix="ocp-conformance-")

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        host = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                host.requested.append(path)
                body = host.documents.get(path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

        return Handler

    def put(self, document: bytes) -> tuple[str, str]:
        """Host a document; (its URI, the path whose requests show it was fetched)."""
        name = f"/documents/{uuid.uuid4()}.json"
        if self.httpd is not None:
            self.documents[name] = document
            return f"http://127.0.0.1:{self.httpd.server_address[1]}{name}", name
        target = Path(self.folder.name) / name.rsplit("/", 1)[1]
        target.write_bytes(document)
        return target.as_uri(), name

    def fetched(self, path: str) -> bool | None:
        """Whether the server requested the path; None when the runner cannot tell (a `file:` URI)."""
        return path in self.requested if self.httpd is not None else None

    def close(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.folder is not None:
            self.folder.cleanup()


class RemoteDocuments:
    """An https document host the runner is given (`--reference-documents-url BASE`), for a server that fetches only
    https. The host's contract, which a registry implements for each check:

    - `PUT BASE/<name>.json` with the document's bytes stores it (201); `GET BASE/<name>.json` serves it;
    - `GET BASE` answers `{"requested": ["<name>.json", ...]}`, the documents fetched so far;
    - `DELETE BASE` forgets them. BASE holds an unguessable part, so it is the only credential.
    The runner reaches the host through the environment's proxy, as urllib does."""

    scheme = "https"

    def __init__(self, base: str, timeout: float = 30) -> None:
        self.base, self.timeout = base.rstrip("/"), timeout

    def _call(self, method: str, url: str, body: bytes | None = None) -> bytes:
        request = urllib.request.Request(url, data=body, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310 (https only)
            return response.read()

    def put(self, document: bytes) -> tuple[str, str]:
        name = f"{uuid.uuid4()}.json"
        uri = f"{self.base}/{name}"
        self._call("PUT", uri, document)
        return uri, name

    def fetched(self, path: str) -> bool | None:
        try:
            requested = json.loads(self._call("GET", self.base)).get("requested", [])
        except (OSError, ValueError):
            return None
        return path in requested

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._call("DELETE", self.base)


def fetch(uri: str, size: int) -> tuple[bytes | None, str | None]:
    """The bytes at a URI the runner can read (`file:`, `http:`, `https:`), at most `size` + 1 of them; or why not."""
    parts = urlsplit(uri)
    try:
        if parts.scheme == "file":
            with open(unquote(parts.path), "rb") as handle:
                return handle.read(size + 1), None
        if parts.scheme in ("http", "https"):
            with urllib.request.urlopen(uri, timeout=30) as response:  # noqa: S310 (scheme checked above)
                return response.read(size + 1), None
    except OSError as exc:
        return None, f"fetching {uri} failed: {type(exc).__name__}: {exc}"
    return None, f"the runner cannot fetch the scheme {parts.scheme!r}"


# Document references --------------------------------------------------------------------------------------------------


def check_references(r: Runner) -> None:
    entry = extension_entry(r.capability)
    if entry is None:
        for check_id in FETCH_CHECKS:
            r.not_applicable(
                check_id, CAPABILITY, FETCH_RULE, "the server does not list the document references extension"
            )
        for check_id in SOLUTION_CHECKS:
            r.not_applicable(
                check_id, CAPABILITY, SOLUTION_RULE, "the server does not list the document references extension"
            )
        return
    support = entry.get("value") if isinstance(entry.get("value"), dict) else {}
    _check_fetch(r, support.get("fetch"))
    _check_solutions(r, support.get("solutions"))


def _check_fetch(r: Runner, fetch_support: dict | None) -> None:
    if not isinstance(fetch_support, dict):
        for check_id in FETCH_CHECKS:
            r.not_applicable(check_id, CAPABILITY, FETCH_RULE, "the extension's fetch is null: no references")
        return
    schemes = fetch_support["uriSchemes"]
    remote = getattr(r, "documents_url", None)
    scheme = (
        "http"
        if "http" in schemes
        else "file"
        if "file" in schemes
        else "https"
        if remote and "https" in schemes
        else None
    )
    if scheme is None:
        for check_id in FETCH_CHECKS:
            r.not_tested(
                check_id,
                CAPABILITY,
                FETCH_RULE,
                f"the server fetches {', '.join(schemes)}; the runner can host documents over http on loopback, "
                "as file: URIs, or over https only on a document host it is given (--reference-documents-url)",
            )
        return
    found = r.any_fitting_input()
    if found is None:
        for check_id in FETCH_CHECKS:
            r.not_tested(check_id, CAPABILITY, FETCH_RULE, NEEDS_INPUT)
        return
    try:
        host = RemoteDocuments(remote) if scheme == "https" else DocumentHost(scheme)
    except OSError as exc:  # pragma: no cover (a loopback socket that cannot open)
        for check_id in FETCH_CHECKS:
            r.not_tested(check_id, CAPABILITY, FETCH_RULE, f"the runner could not host documents: {exc}")
        return
    try:
        fetched_one = _hosting(r, host, ("reference-input",), _check_input, *found)
        _hosting(
            r, host, ("reference-digest-checked", "reference-size-checked"), _check_digest_and_size, fetched_one, *found
        )
        _hosting(r, host, ("reference-size-limit",), _check_document_limit, fetch_support["maxDocumentBytes"], *found)
        _hosting(r, host, ("reference-evaluate-solution",), _check_evaluate_solution)
    finally:
        host.close()


def _hosting(r: Runner, host: DocumentHost, check_ids: tuple[str, ...], check, *args: Any) -> Any:
    """Run a reference check; when the document host refuses a document (a remote host that is down, say), the
    checks it would have made are NOT_TESTED: the server was never given the reference."""
    try:
        return check(r, host, *args)
    except OSError as exc:
        for check_id in check_ids:
            if not any(c.id == check_id for c in r.report.checks):
                r.not_tested(check_id, CAPABILITY, FETCH_RULE, f"the document host refused a test document: {exc}")
        return None


def _same_answer(inline: Reply, by_reference: Reply) -> list[str]:
    """What differs between two answers about the same problem: their kind (and a Failure's code), validity and
    issues."""
    if by_reference.kind != inline.kind or by_reference.failure_code != inline.failure_code:
        return [f"by reference the server answered {by_reference.describe()}, inline {inline.describe()}"]
    a, b = inline.message or {}, by_reference.message or {}
    problems = []
    if a.get("valid") != b.get("valid"):
        problems.append(f"valid is {b.get('valid')} by reference, {a.get('valid')} inline")
    if sorted(map(issue_key, a.get("issues", []))) != sorted(map(issue_key, b.get("issues", []))):
        problems.append("the issues by reference differ from those inline")
    return problems


def _check_input(r: Runner, host: DocumentHost, input_: dict, selection: dict) -> bool:
    """Validate with the input by reference answers as inline. Returns whether the server was seen to fetch a
    well-formed reference and use it, which the digest and size checks need."""
    document = compact(input_)
    uri, _ = host.put(document)
    inline = r.call("validate", r.problem_request("ValidateRequest", input_, selection))
    by_ref = r.call(
        "validate",
        with_references(
            r.problem_request("ValidateRequest", input_, selection), ["input"], input=describe(document, uri)
        ),
    )
    if inline.kind != "ValidateResult":
        r.not_tested(
            "reference-input",
            CAPABILITY,
            FETCH_RULE,
            f"validate with the input inline answered {inline.describe()}, so there is no answer to compare",
        )
        return False
    return r.verdict(
        "reference-input",
        CAPABILITY,
        FETCH_RULE,
        _same_answer(inline, by_ref),
        f"validate with the input by reference ({uri.split(':', 1)[0]}) answered as inline: {inline.describe()}",
    )


def _check_digest_and_size(r: Runner, host: DocumentHost, fetched_one: bool, input_: dict, selection: dict) -> None:
    """A wrong digest or size gets DOCUMENT_UNAVAILABLE. That answer shows the check only from a server seen to fetch
    a well-formed reference from this host (reference-input), and that fetched these documents when the host can
    tell: otherwise a server that cannot reach the host gives the same answer."""
    if not fetched_one:
        for check_id in ("reference-digest-checked", "reference-size-checked"):
            r.not_tested(
                check_id,
                CAPABILITY,
                FETCH_RULE,
                "the server did not answer a well-formed reference as inline (reference-input), so a "
                "DOCUMENT_UNAVAILABLE would not show it checked the reference",
            )
        return
    document = compact(input_)
    problems = []
    uri, path = host.put(document)
    reply = r.call(
        "validate",
        with_references(
            r.problem_request("ValidateRequest", input_, selection),
            ["input"],
            input=describe(document, uri, digest={"sha256": "0" * 64}),
        ),
    )
    problems += _unavailable(reply, "a reference whose digest is not its document's")
    r.verdict(
        "reference-digest-checked",
        CAPABILITY,
        FETCH_RULE,
        problems,
        "a reference with the wrong digest got DOCUMENT_UNAVAILABLE, not retryable",
        unobserved=_not_fetched(host, [path]),
    )
    problems, paths = [], []
    for size, what in ((len(document) - 1, "smaller"), (len(document) + 1, "larger")):
        uri, path = host.put(document)
        paths.append(path)
        reply = r.call(
            "validate",
            with_references(
                r.problem_request("ValidateRequest", input_, selection),
                ["input"],
                input=describe(document, uri, size=size),
            ),
        )
        problems += _unavailable(reply, f"a reference whose size is {what} than its document")
    r.verdict(
        "reference-size-checked",
        CAPABILITY,
        FETCH_RULE,
        problems,
        "references whose size is one byte smaller and one byte larger than the document got DOCUMENT_UNAVAILABLE",
        unobserved=_not_fetched(host, paths),
    )


def _not_fetched(host: DocumentHost, paths: list[str]) -> str | None:
    """Why a DOCUMENT_UNAVAILABLE shows nothing: the host saw the server never fetch a document it can only find
    wrong by reading it."""
    if any(host.fetched(path) is False for path in paths):
        return (
            "the server answered DOCUMENT_UNAVAILABLE without fetching the document, so the answer does not show it "
            "checked the reference"
        )
    return None


def _unavailable(reply: Reply, what: str) -> list[str]:
    if reply.failure_code != "DOCUMENT_UNAVAILABLE":
        return [f"{what} answered {reply.describe()}, expected a Failure DOCUMENT_UNAVAILABLE"]
    if (reply.message.get("error") or {}).get("retryable") is not False:
        return [f"{what}: the DOCUMENT_UNAVAILABLE is retryable; a mismatch is not"]
    return []


def _check_document_limit(r: Runner, host: DocumentHost, maximum: int, input_: dict, selection: dict) -> None:
    if maximum >= MAX_SAFE_INTEGER:
        r.not_applicable("reference-size-limit", CAPABILITY, FETCH_RULE, "maxDocumentBytes is the largest size")
        return
    document = compact(input_)
    uri, path = host.put(document)
    reply = r.call(
        "validate",
        with_references(
            r.problem_request("ValidateRequest", input_, selection),
            ["input"],
            input=describe(document, uri, size=maximum + 1),
        ),
    )
    problems = []
    if reply.failure_code != "LIMIT_EXCEEDED":
        problems.append(
            f"a reference of {maximum + 1} bytes, over maxDocumentBytes {maximum}, answered {reply.describe()}, "
            "expected a Failure LIMIT_EXCEEDED"
        )
    # The document itself is small: only its reference claims a size over the limit. So the answer alone does not
    # show the rule ("nothing is fetched"); the host must have seen the server not fetch it.
    fetched = host.fetched(path)
    if fetched:
        problems.append("the server fetched a reference whose size is over maxDocumentBytes")
    r.verdict(
        "reference-size-limit",
        CAPABILITY,
        FETCH_RULE,
        problems,
        f"a reference of {maximum + 1} bytes got LIMIT_EXCEEDED and was not fetched",
        unobserved=(
            f"a reference of {maximum + 1} bytes got LIMIT_EXCEEDED, but the runner cannot tell whether the server "
            + (
                "fetched it (a file: URI leaves no record)"
                if host.scheme == "file"
                else "fetched it (the document host's list of fetched documents could not be read)"
            )
            if fetched is None
            else None
        ),
    )


def _check_evaluate_solution(r: Runner, host: DocumentHost) -> None:
    """Evaluate takes its solution by reference: the first evaluation case that applies, answered as inline."""
    case = next(
        (
            c
            for c in (r.package.cases if r.package else [])
            if c.layer == EVALUATION
            and c.expected.get("valid")
            and r.fits(c.request["input"], as_request_selection(c.request["objectives"], c.request["constraints"]))
        ),
        None,
    )
    if case is None:
        r.not_tested("reference-evaluate-solution", CAPABILITY, FETCH_RULE, "no evaluation case applies to this server")
        return
    request = case.request
    selection = as_request_selection(request["objectives"], request["constraints"])
    message = r.problem_request(
        "EvaluateRequest", request["input"], selection, solution=copy.deepcopy(request["solution"])
    )
    inline = r.call("evaluate", message)
    input_document, solution_document = compact(request["input"]), compact(request["solution"])
    input_uri, _ = host.put(input_document)
    solution_uri, _ = host.put(solution_document)
    by_ref = r.call(
        "evaluate",
        with_references(
            message,
            ["input", "solution"],
            solveId=f"conformance-{uuid.uuid4()}",
            input=describe(input_document, input_uri),
            solution=describe(solution_document, solution_uri),
        ),
    )
    problems = _same_answer(inline, by_ref)
    if inline.kind != "EvaluateResult":
        r.not_tested(
            "reference-evaluate-solution",
            CAPABILITY,
            FETCH_RULE,
            f"evaluate with {case.name} inline answered {inline.describe()}, so there is no answer to compare",
        )
        return
    if not problems:
        tolerance = r.package.tolerance_of_combined(inline.message.get("combinedObjective"))
        if not within(inline.message.get("combinedObjective"), by_ref.message.get("combinedObjective"), tolerance):
            problems.append("the combined objective by reference differs from the one inline")
    r.verdict(
        "reference-evaluate-solution",
        CAPABILITY,
        FETCH_RULE,
        problems,
        f"evaluate with the input and solution of {case.name} by reference answered as inline",
    )


def _check_solutions(r: Runner, solutions: dict | None) -> None:
    found = r.any_fitting_input()
    if not isinstance(solutions, dict):
        r.not_applicable("solution-by-reference", CAPABILITY, SOLUTION_RULE, "the extension's solutions is null")
        if found is None:
            r.not_tested("solution-by-reference-refused", CAPABILITY, SOLUTION_RULE, NEEDS_INPUT)
            return
        reply, _ = r.solve(with_references(r.problem_request("SolveRequest", *found), solution_by_reference=True))
        r.expect_failure(
            "solution-by-reference-refused",
            CAPABILITY,
            SOLUTION_RULE,
            reply,
            {"INVALID_REQUEST"},
            "asking a server that returns no solutions by reference for one",
        )
        return
    r.not_applicable(
        "solution-by-reference-refused", CAPABILITY, SOLUTION_RULE, "the server returns solutions by reference"
    )
    if found is None:
        r.not_tested("solution-by-reference", CAPABILITY, SOLUTION_RULE, NEEDS_INPUT)
        return
    # The first case input whose solve returns a plan: a server may find none for some inputs.
    candidates = [(i, s) for _, i, s in r.valid_inputs() if r.fits(i, s)] or [found]
    reply = None
    for candidate in candidates[:5]:
        reply, _ = r.solve(with_references(r.problem_request("SolveRequest", *candidate), solution_by_reference=True))
        if reply.kind != "SolveResult" or reply.message.get("solution") is not None:
            found = candidate
            break
    if reply.kind != "SolveResult":
        r.verdict("solution-by-reference", CAPABILITY, SOLUTION_RULE, [f"the solve answered {reply.describe()}"], "")
        return
    reference = reply.message.get("solution")
    if reference is None:
        r.not_tested("solution-by-reference", CAPABILITY, SOLUTION_RULE, "no solve of a case input returned a solution")
        return
    if not is_reference(reference):
        r.verdict(
            "solution-by-reference",
            CAPABILITY,
            SOLUTION_RULE,
            ["the solve asked for its solution by reference, and the result carries it inline"],
            "",
        )
        return
    scheme = urlsplit(reference["uri"]).scheme
    problems = []
    if by_reference(reply.message) != ["solution"]:
        problems.append('the result does not list the extension with byReference ["solution"]')
    if scheme != solutions["uriScheme"]:
        problems.append(f"the reference's scheme is {scheme}, the capability declares {solutions['uriScheme']}")
    if scheme not in ("file", "http", "https"):
        r.not_tested(
            "solution-by-reference", CAPABILITY, SOLUTION_RULE, f"the runner cannot fetch the scheme {scheme!r}"
        )
        return
    data, why = fetch(reference["uri"], reference["size"])
    if data is None:
        problems.append(why)
    else:
        if len(data) != reference["size"]:
            problems.append(f"the document is {len(data)} bytes or more, the reference says {reference['size']}")
        elif hashlib.sha256(data).hexdigest() != reference["digest"]["sha256"]:
            problems.append("the document's SHA-256 is not the reference's digest")
        else:
            problems += _solution_problems(r, data, reply.message, *found)
    r.verdict(
        "solution-by-reference",
        CAPABILITY,
        SOLUTION_RULE,
        problems,
        f"the solution came back by reference ({scheme}), matched its size and digest, and "
        + (
            "measures as the result says"
            if r.package
            else "satisfies the served solution schema (without the package, it was not measured)"
        ),
    )


def _solution_problems(r: Runner, data: bytes, result: dict, input_: dict, selection: dict) -> list[str]:
    try:
        solution = schema.loads_strict(data)
    except schema.NotStrictJson as exc:
        return [f"the document is not strict JSON: {exc}"]
    errors = schema.schema_errors(r.capability["problemDefinition"]["solutionSchema"], solution)
    if errors:
        return [f"the document is not a solution of the served schema: {errors[0]}"]
    if r.package is None:
        return []
    check = r.call("evaluate", r.problem_request("EvaluateRequest", input_, selection, solution=solution))
    if check.kind != "EvaluateResult" or not check.message.get("valid"):
        return [f"evaluating the fetched solution answered {check.describe()}"]
    if not within(
        result.get("combinedObjective"),
        check.message.get("combinedObjective"),
        r.package.tolerance_of_combined(result.get("combinedObjective")),
    ):
        return ["the fetched solution's combined objective is not the result's"]
    return []
