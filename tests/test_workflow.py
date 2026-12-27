"""The weekly workflow: its own shell steps and admin_api.sh, against a service on this computer."""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

GITHUB = Path(__file__).resolve().parents[1] / ".github"
WORKFLOW = (GITHUB / "workflows/weekly-digest.yml").read_text(encoding="utf-8")
DIGEST = {
    "count": 2, "delivery_id": 17, "subject": "2 new papers", "html": "<p>Two</p>", "text": "Two", "markdown": "# Two",
    "paths": ["/publ/work1407", "/publ/work1408"], "recipients": ["Ann Lee <ann@example.org>", "bob@example.org"],
}
CONFIRMED = (200, {"ok": True, "marked": 2})
RESTARTING = (404, {"message": "Application not found"})

pytestmark = pytest.mark.skipif(not all(map(shutil.which, ("bash", "curl", "jq"))), reason="needs bash, curl and jq")


def _script(step: str) -> str:
    """The run: block of a step, found by its id. The rest of the file is for GitHub."""
    after = re.search(rf"\n        id: {step}\n(.*?)(?=\n      - |\Z)", WORKFLOW, re.S)[1]
    return textwrap.dedent(re.search(r"        run: \|\n((?:          .*\n|\n)+)", after + "\n")[1])


@pytest.fixture
def run(tmp_path):
    """Runs one step while the service gives these answers in turn; it repeats the last one."""
    answers: list = []
    calls: list[tuple] = []

    class Service(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            calls.append((self.path, self.headers["X-Admin-Token"]))
            status, body = answers.pop(0) if len(answers) > 1 else answers[0]
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Service)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    shutil.copytree(GITHUB / "scripts", tmp_path / ".github/scripts")

    def run_step(step: str, *replies, **env) -> SimpleNamespace:
        answers[:], calls[:] = replies, []
        output, summary = tmp_path / "output.txt", tmp_path / "summary.txt"
        for file in (output, summary):
            file.write_text("")
        done = subprocess.run(
            ["bash", "-e", "-c", _script(step)], cwd=tmp_path, capture_output=True, text=True, timeout=60,
            env={"PATH": os.environ["PATH"], "BASE_URL": f"http://127.0.0.1:{server.server_port}/", "ADMIN_TOKEN": "secret-token",
                 "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary), "NO_PROXY": "*", **env},
        )
        return SimpleNamespace(
            code=done.returncode, log=done.stdout + done.stderr, output=dict(line.split("=", 1) for line in output.read_text().splitlines()),
            summary=summary.read_text(), errors=re.findall(r"^::error title=(.+?)::(.+)$", done.stdout, re.M), calls=list(calls),
        )

    yield run_step
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("step", ["prepare", "preview"])
def test_the_digest_is_handed_to_the_mail_step(run, tmp_path, step) -> None:
    done = run(step, (200, DIGEST))
    assert (done.code, done.errors) == (0, []) and [token for _path, token in done.calls] == ["secret-token"]
    assert (tmp_path / "digest.html").read_text() == "<p>Two</p>\n" and (tmp_path / "digest.txt").read_text() == "Two\n"
    assert done.output["subject"] == "2 new papers" and done.output["recipients"] == "Ann Lee <ann@example.org>,bob@example.org"
    if step == "prepare":
        assert (done.output["count"], done.output["delivery_id"]) == ("2", "17") and "/publ/work1408" in done.summary


@pytest.mark.parametrize("step", ["prepare", "preview"])
def test_recipients_are_hidden_in_the_log(run, step) -> None:
    """Logs of a public repository are public. GitHub hides exact matches only, so an address in a name needs its own line."""
    log = run(step, (200, DIGEST)).log
    masks = re.findall(r"^::add-mask::(.+)$", log, re.M)
    assert sorted(masks) == ["Ann Lee <ann@example.org>", "ann@example.org", "bob@example.org"]
    assert "@" not in re.sub(r"^::add-mask::.*$", "", log, flags=re.M)


def test_a_week_without_papers_sends_nothing(run) -> None:
    done = run("prepare", (200, {"count": 0, "message": "No new papers"}))
    assert (done.code, done.output) == (0, {"count": "0"}) and done.summary


@pytest.mark.parametrize("answer, words", [
    ((500, {"detail": "The listing\nlost 90% of its papers"}), "The listing lost 90%25 of its papers"), ((401, {"detail": "No"}), "BIS_ADMIN_TOKEN"),
    (RESTARTING, "Application not found"), ((404, {"detail": "Not Found"}), r"404\W+Not Found"), ((409, {"detail": "A check is already running"}), "A check is already running"),
    ((502, {"message": "Application failed to respond"}), "Application failed to respond"),
    ((503, {"detail": "MAIL_TO is not set"}), "MAIL_TO is not set"), ((200, "<html>Sign in</html>"), "<html>Sign in</html>"),
    ((200, {**DIGEST, "recipients": []}), "recipients"), ((200, {"count": 2}), "delivery_id"),
])
def test_a_failure_is_explained_in_one_line(run, answer, words) -> None:
    done = run("prepare", answer)
    assert done.code != 0 and len(done.calls) == 1, "a check takes minutes and must not be repeated"
    assert len(done.errors) == 1 and re.search(words, done.errors[0][1]) and "jq:" not in done.log
    assert done.summary and not {"secret-token", "127.0.0.1"} & set(re.split(r"[\s/:]+", done.log + done.summary))


def test_the_confirmation_waits_for_a_service_that_restarts(run) -> None:
    done = run("confirm", RESTARTING, (409, {"detail": "busy"}), CONFIRMED, DELIVERY_ID="17", RETRIES="2")
    assert (done.code, done.errors) == (0, []) and [path for path, _token in done.calls] == ["/admin/confirm-delivery?delivery_id=17"] * 3


def test_an_unconfirmed_mail_is_not_sent_again(run) -> None:
    """The natural reaction to a red run is to run it again, which would mail the same digest once more."""
    done = run("confirm", (500, {"detail": "OperationalError: database is locked"}), DELIVERY_ID="17", RETRIES="1")
    assert done.code != 0 and len(done.calls) == 2 and len(done.errors) == 2
    for text in (done.errors[1][1], done.summary):
        assert "/admin/confirm-delivery?delivery_id=17" in text and "secret-token" not in text


def test_the_confirmation_keeps_trying_for_two_minutes() -> None:
    step = WORKFLOW[WORKFLOW.index("\n        id: confirm\n"):]
    assert re.search(r"\n          RETRIES: (\d+)\n", step)[1] == "7", "1 + 2 + 4 + ... + 64 seconds"
