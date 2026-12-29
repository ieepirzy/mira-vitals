"""measure.yml: which run and commit are measured, and against which baseline."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "measure.yml"
STEPS = yaml.safe_load(WORKFLOW.read_text())["jobs"]["measure"]["steps"]


def step(name):
    return next(s for s in STEPS if s.get("name") == name)


def bash(script, **env):
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    ("run_id", "commit", "ok"),
    [("12", "a" * 40, True), ("12", "", False), ("", "a" * 40, False), ("12", "main", False)],
)
def test_a_run_is_named_with_its_commit(run_id, commit, ok):
    first = STEPS[0]
    assert first["if"] == "inputs.run-id != '' || inputs.commit != ''"
    assert (bash(first["run"], RUN_ID=run_id, COMMIT=commit).returncode == 0) is ok


def test_the_code_and_the_reports_are_of_that_run():
    checkout = next(s for s in STEPS if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ inputs.commit }}"
    reports = step("Fetch the reports the gating test run produced")["with"]
    assert reports["run-id"] == "${{ inputs.run-id || github.run_id }}"
    assert reports["github-token"] == "${{ inputs.run-id != '' && github.token || '' }}"


def test_only_a_commit_of_the_default_branch_is_run(tmp_path):
    guard = step("That commit is on the default branch")
    assert guard["if"] == "inputs.commit != ''" and "continue-on-error" not in guard
    checkout = next(i for i, s in enumerate(STEPS) if s.get("uses", "").startswith("actions/checkout@"))
    assert STEPS.index(guard) == checkout + 1  # before anything of the commit runs
    assert not any("pip install" in s.get("run", "") for s in STEPS[: checkout + 1])

    origin, clone = tmp_path / "origin", tmp_path / "clone"

    def git(*args, cwd=origin):
        config = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        done = subprocess.run(["git", *config, *args], cwd=cwd, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    origin.mkdir()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "one")
    older = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "two")
    newest = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "topic")
    git("commit", "-q", "--allow-empty", "-m", "three")
    topic = git("rev-parse", "HEAD")
    git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    git("branch", "-f", "main", topic, cwd=clone)  # a local branch of that name proves nothing

    def allowed(commit, branch="main"):
        script = f"cd '{clone}'\n{guard['run']}"
        return bash(script, COMMIT=commit, DEFAULT_BRANCH=branch).returncode == 0

    assert allowed(older) and allowed(newest)
    assert not allowed(topic)
    assert not allowed("f" * 40)  # unknown here
    assert not allowed(newest, branch="gone")  # nothing to compare with


@pytest.mark.parametrize(("commit", "seen"), [("b" * 40, "b" * 40), ("", "a" * 40)])
def test_the_collector_is_told_the_measured_commit(tmp_path, commit, seen):
    collector = tmp_path / "mira-vitals"
    collector.write_text('#!/bin/bash\necho "sha=$GITHUB_SHA"\n')
    collector.chmod(0o755)
    script = step("Analyze, report and export")["run"]
    script = script.replace("${{ inputs.tests-python-version }}", "").replace("${{ inputs.gate }}", "true")
    assert "${{" not in script
    done = bash(script, PATH=f"{tmp_path}:{os.environ['PATH']}", GITHUB_SHA="a" * 40, COMMIT=commit)
    assert done.stdout.split() == [f"sha={seen}"], done.stderr


def snapshot(run, created, branch="main", repository=1, expired=False):
    return {
        "expired": expired,
        "created_at": created,
        "workflow_run": {"id": run, "head_branch": branch, "repository_id": 1, "head_repository_id": repository},
    }


@pytest.mark.parametrize(
    ("artifacts", "found"),
    [
        ([snapshot(5, "2026-01-02"), snapshot(6, "2026-01-03"), snapshot(4, "2026-01-01")], "run_id=6\n"),
        ([snapshot(5, "2026-01-02"), snapshot(6, "2026-01-03", branch="topic")], "run_id=5\n"),
        ([snapshot(5, "2026-01-02"), snapshot(6, "2026-01-03", repository=2)], "run_id=5\n"),
        ([snapshot(5, "2026-01-02"), snapshot(6, "2026-01-03", expired=True)], "run_id=5\n"),
        ([snapshot(5, "2026-01-02"), snapshot(99, "2026-01-03")], "run_id=5\n"),
        ([], ""),
        (None, None),
    ],
    ids=["newest", "another branch", "a fork", "expired", "this run", "none yet", "no answer"],
)
def test_the_baseline_is_the_default_branchs_newest_snapshot(tmp_path, artifacts, found):
    asked = []

    class Api(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(503 if artifacts is None else 200)
            self.end_headers()
            self.wfile.write(json.dumps({"artifacts": artifacts}).encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    output = tmp_path / "output"
    try:
        done = bash(
            step("Resolve the previous default-branch run")["run"].replace("python -", "python3 -", 1),
            GITHUB_API_URL=f"http://127.0.0.1:{server.server_port}",
            GITHUB_REPOSITORY="owner/name",
            GITHUB_RUN_ID="99",
            GITHUB_TOKEN="x",
            GITHUB_OUTPUT=str(output),
            DEFAULT_BRANCH="main",
        )
    finally:
        server.shutdown()
        server.server_close()
    assert asked == ["/repos/owner/name/actions/artifacts?name=code-health-main&per_page=100"]
    if found is None:  # could not find out: said, not taken for "none yet"
        assert done.returncode != 0 and "baseline lookup failed" in done.stderr
    else:
        assert done.returncode == 0 and output.read_text() == found, done.stderr
