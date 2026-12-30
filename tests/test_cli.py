"""The command line: exit codes and a JSON report that is a valid Conformance message."""

from __future__ import annotations

import hashlib
import json

from conftest import ROUTING_VEHICLES, mcp_command, running_http, running_mcp_http

from ocp_conformance import cli, schema


def test_http_json_report(capsys) -> None:
    with running_http() as url:
        code = cli.main(["--http", url, "--definition", str(ROUTING_VEHICLES), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert schema.core_errors("Conformance", report) == []
    assert report["problemDefinitions"] == [{"id": "routing.vehicles", "version": "0.3.0"}]
    assert "artifact" not in report  # a check of a running server by its address has no artifact
    assert all(c["status"] in ("PASS", "NOT_APPLICABLE") for c in report["checks"])
    assert all("rule: https://" in c["reason"] for c in report["checks"])


def test_mcp_text_report_and_failing_exit(capsys) -> None:
    command = " ".join(mcp_command("wrong-metric"))
    code = cli.main(["--mcp-command", command, "--definition", str(ROUTING_VEHICLES)])
    text = capsys.readouterr().out
    assert code == 1
    assert "FAIL  evaluation-case/feasible-plan" in text
    assert "does not conform" in text


def test_mcp_url_json_report(capsys) -> None:
    with running_mcp_http() as url:
        code = cli.main(["--mcp-url", url, "--definition", str(ROUTING_VEHICLES), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    assert schema.core_errors("Conformance", report) == []
    assert all(c["status"] in ("PASS", "NOT_APPLICABLE") for c in report["checks"])


def test_mcp_url_must_be_http(capsys) -> None:
    assert cli.main(["--mcp-url", "ftp://127.0.0.1/mcp"]) == 2
    assert "not an http or https URL" in capsys.readouterr().err


def test_artifact_digest(tmp_path, capsys) -> None:
    artifact = tmp_path / "server.whl"
    artifact.write_bytes(b"exact bytes")
    with running_http() as url:
        cli.main(["--http", url, "--artifact", str(artifact), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["artifact"]["sha256"] == hashlib.sha256(b"exact bytes").hexdigest()


def test_the_runner_names_itself_over_http() -> None:
    """Every HTTP request carries the runner's User-Agent, so that a server's operator can tell its calls apart."""
    import http.server
    import threading

    from ocp_conformance.binding import USER_AGENT
    from ocp_conformance.http_binding import HttpBinding
    from ocp_conformance.mcp_binding import _http_client

    seen = []

    class Recording(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("User-Agent"))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recording)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, _, error = HttpBinding(f"http://127.0.0.1:{httpd.server_address[1]}").send("GET", "/", None)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert (status, error) == (204, None)
    assert seen == [USER_AGENT] and USER_AGENT.startswith("ocp-conformance/")
    assert _http_client().headers["User-Agent"] == USER_AGENT
