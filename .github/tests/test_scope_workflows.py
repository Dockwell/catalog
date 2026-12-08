#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Run with python3 .github/tests/test_scope_workflows.py (requires Bash and jq)."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
REPO = "Dockwell/catalog"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
BASE = {"ref": "main", "repo": {"id": 1, "full_name": REPO}}


def pull(number, sha, ref, repo_id=1, **overrides):
    return {
        "number": number, "state": "open", "base": BASE,
        "head": {"sha": sha, "ref": ref, "repo": {"id": repo_id}},
        **overrides,
    }


def step(workflow, job, index=0):
    """Extract the workflow's shell block without a YAML package."""
    source = (WORKFLOWS / f"{workflow}.yml").read_text()
    job_body = re.split(r"\n  \w+: *\n", source.split(f"\n  {job}:\n", 1)[1])[0]
    blocks = re.findall(r"^        run: \|\n((?: {10}[^\n]*\n|\n)+)", job_body, re.M)
    return dedent(blocks[index])


def target(run_id):
    return f"https://github.com/{REPO}/actions/runs/{run_id}"


def fake_gh(args):
    """Serve synthetic responses and retain status writes between shell steps."""
    command, *args = args
    assert command == "api"
    path = next(arg for arg in args if arg.startswith(f"repos/{REPO}/"))
    path = path.removeprefix(f"repos/{REPO}/")
    fixture = Path(os.environ["SCOPE_FIXTURE"])
    data = json.loads(fixture.read_text())

    if path == data.get("fail_api"):
        sys.exit(1)
    if path == "pulls":
        assert "-X" in args and "GET" in args and "--paginate" in args and "base=main" in args
        key = "source" if "state=all" in args else "open"
        if key == "source":
            assert "head=fixture-fork:topic" in args
        else:
            assert "state=open" in args
        for page in data[key]:
            print(json.dumps(page))
    elif path.startswith("pulls/") and path.endswith("/reviews"):
        number = path.split("/")[1]
        for page in data["reviews"][number]:
            print(json.dumps(page))
    elif path.startswith("pulls/"):
        print(json.dumps(data["pulls"][path.split("/")[1]]))
    elif path.startswith("collaborators/"):
        print(data["permissions"][path.split("/")[1]])
    elif path.startswith("commits/") and path.endswith("/status?per_page=100"):
        assert "--paginate" in args
        statuses = data["statuses"].get(path.split("/")[1], [])
        print(json.dumps({"statuses": [{"context": "unrelated", "state": "success"}]}))
        print(json.dumps({"statuses": statuses[:1]}))
    elif path.startswith("commits/") and path.endswith("/statuses?per_page=100"):
        statuses = data["statuses"].get(path.split("/")[1], [])
        page_size = data.get("history_page_size", 100)
        for start in range(0, max(1, len(statuses)), page_size):
            print(json.dumps(statuses[start:start + page_size]))
            if "--paginate" not in args:
                break
    elif path.startswith("statuses/"):
        sha = path.split("/")[1]
        fields = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "-f")
        assert fields["context"] == "bump scope"

        def record(status):
            status = {"id": len(data["posts"]) + 1, **status}
            data["posts"].append({"head": sha, **status})
            data["statuses"].setdefault(sha, []).insert(0, status)
            return status

        if fields["state"] != "pending" and "racing_marker" in data:
            record(data.pop("racing_marker"))
        status = record(fields)
        fixture.write_text(json.dumps(data))
        print(status["id"] if "--jq" in args else json.dumps(status))
    else:
        raise AssertionError(f"Unexpected GitHub API path: {path}")


class ScopeWorkflows(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        (self.directory / "gh").symlink_to(Path(__file__).resolve())
        self.fixture = self.directory / "api.json"
        self.fork = pull(81, HEAD, "topic", repo_id=2)
        self.app = pull(82, HEAD, "bump/fixture-major")
        self.moved_fork = pull(81, OTHER_HEAD, "topic", repo_id=2)
        self.write({
            "source": [[self.fork]], "open": [[self.fork], [self.app]],
            "pulls": {"81": self.fork, "82": self.app},
            "reviews": {"82": [[]]}, "permissions": {"maintainer": "write"},
            "statuses": {}, "posts": [],
        })

    def data(self):
        return json.loads(self.fixture.read_text())

    def write(self, data):
        self.fixture.write_text(json.dumps(data))

    def update(self, **values):
        self.write({**self.data(), **values})

    def shell(self, workflow, job, index=0, fail=False, **overrides):
        output = self.directory / "output"
        output.write_text("")
        env = {
            **os.environ,
            "PATH": f"{self.directory}:{os.environ['PATH']}",
            "SCOPE_FIXTURE": str(self.fixture),
            "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(self.directory),
            "GITHUB_REPOSITORY": REPO, "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "100", "REPOSITORY_ID": "1", "NUMBER": "81",
            "HEAD": HEAD, "EXPECTED_HEAD": HEAD, "BACKFILL": "false",
            "EVENT": "pull_request", "WORKFLOW": ".github/workflows/scope-signal.yml",
            "HEAD_REPO_ID": "2", "HEAD_OWNER": "fixture-fork", "HEAD_BRANCH": "topic",
            **overrides,
        }
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step(workflow, job, index)],
            env=env, cwd=self.directory, capture_output=True, text=True,
        )
        if fail:
            self.assertNotEqual(result.returncode, 0)
        else:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def mark(self, run_id="100", **env):
        self.shell("scope", "mark", GITHUB_RUN_ID=run_id, **env)

    def current(self, **env):
        return self.shell("scope-verdict", "current", **env)

    def post(self, state, run_id="100", **env):
        self.shell("scope-verdict", "post", STATE=state, DESCRIPTION="Verdict",
                   GITHUB_RUN_ID=run_id, **env)

    def latest(self):
        return self.data()["statuses"][HEAD][0]

    def move_fork(self):
        wrong_base = pull(6, HEAD, "other-base", base={**BASE, "ref": "next"})
        wrong_repo = pull(7, HEAD, "other-repo", base={**BASE, "repo": {"id": 3}})
        closed = pull(8, HEAD, "closed", state="closed")
        self.update(
            source=[[self.moved_fork]], pulls={"81": self.moved_fork, "82": self.app},
            open=[[self.moved_fork, wrong_base, wrong_repo, closed], [self.app]],
        )

    def test_moved_fork_uses_the_app_pull_and_current_reviews(self):
        pair = self.shell("scope", "resolve")
        self.assertEqual(pair["event_number"], "81")
        self.mark(NUMBER=pair["event_number"], HEAD=pair["event_head"])
        self.move_fork()
        selected = self.current()
        self.assertEqual(selected, {"head": HEAD, "number": "82"})

        (self.directory / "whose.json").write_text(json.dumps({"number": int(selected["number"])}))
        approval = {
            "state": "APPROVED", "user": {"login": "maintainer"},
            "submitted_at": "2026-01-01T03:00:01Z", "commit_id": HEAD,
        }
        change_request = {**approval, "state": "CHANGES_REQUESTED", "submitted_at": "2026-01-01T03:00:02Z"}
        for pages, expected in [
            ([[approval]], "true"),
            ([[approval], [change_request]], "false"),
            ([[{**approval, "commit_id": OTHER_HEAD}]], "false"),
        ]:
            with self.subTest(reviews=pages):
                self.update(reviews={"82": pages})
                self.shell("scope-read", "scope", index=4, HEAD=selected["head"])
                self.assertEqual((self.directory / "approved").read_text().strip(), expected)
        self.post("failure", NUMBER=selected["number"], HEAD=selected["head"])
        self.assertEqual(self.latest()["state"], "failure")
        self.assertEqual({write["head"] for write in self.data()["posts"]}, {HEAD})

    def test_preflight_finds_the_open_app_pull_or_skips_the_head(self):
        self.move_fork()
        for source in [self.moved_fork, {**self.fork, "state": "closed"}]:
            with self.subTest(source=source):
                self.update(source=[[source]])
                pair = self.shell("scope", "resolve")
                self.assertEqual((pair["event_number"], pair["event_head"]), ("82", HEAD))
        self.update(open=self.data()["open"][:1])
        self.assertEqual(self.shell("scope", "resolve"), {"batches": "[]"})
        self.assertEqual(self.current(), {})
        self.assertEqual(self.data()["posts"], [])

    def test_blocked_request_leaves_pending_for_the_backfill(self):
        self.mark()
        self.assertEqual(self.current(), {"head": HEAD, "number": "81"})
        self.post("success")
        self.assertEqual(self.latest()["state"], "success")

        # Only the pre-queue job executes for the blocked request.
        self.mark("101")
        self.assertEqual(self.latest()["state"], "pending")
        self.assertEqual(self.latest()["target_url"], target("101"))

        backfill = self.current(BACKFILL="true", GITHUB_RUN_ID="102")
        self.assertEqual(backfill, {"head": HEAD, "number": "81"})
        self.shell("scope-verdict", "pending", GITHUB_RUN_ID="102", NUMBER=backfill["number"])
        self.post("failure", run_id="102")
        self.assertEqual(self.latest()["state"], "failure")
        self.assertEqual(self.latest()["target_url"], target("102"))
        self.assertEqual(self.current(BACKFILL="true"), {})

    def test_an_older_verdict_cannot_overwrite_a_new_request_or_verdict(self):
        self.mark()
        self.assertEqual(self.current()["head"], HEAD)
        self.mark("101")
        self.assertEqual(self.current(), {})
        self.post("success")
        self.assertEqual([status["state"] for status in self.data()["posts"]], ["pending", "pending"])

        self.assertEqual(self.current(GITHUB_RUN_ID="101")["head"], HEAD)
        self.post("failure", run_id="101")
        self.post("success")
        self.post("success", run_id="101")
        self.assertEqual(self.latest()["state"], "failure")
        self.assertEqual(len(self.data()["posts"]), 3)

    def test_backfill_reads_after_its_marker_and_yields_to_an_event(self):
        for state in (None, "pending", "error", "success", "failure"):
            with self.subTest(state=state):
                statuses = [{"context": "bump scope", "state": state}] if state else []
                self.update(statuses={HEAD: statuses})
                self.assertEqual(bool(self.current(BACKFILL="true")), state not in ("success", "failure"))
        self.update(statuses={})
        self.shell("scope-verdict", "pending")
        self.mark("101")
        self.post("success")
        self.assertEqual(self.latest()["target_url"], target("101"))

    def test_writer_restores_pending_that_landed_after_its_guard(self):
        for page_size in (100, 2):
            with self.subTest(history_page_size=page_size):
                self.update(statuses={}, posts=[], history_page_size=page_size)
                self.mark()
                self.assertEqual(self.current()["head"], HEAD)
                self.update(racing_marker={
                    "context": "bump scope", "state": "pending", "target_url": target("101"),
                })

                self.post("success")

                self.assertEqual(self.latest()["state"], "pending")
                self.assertEqual(self.latest()["target_url"], target("101"))
                self.assertEqual([status["state"] for status in self.data()["posts"]],
                                 ["pending", "pending", "success", "pending"])
                self.assertEqual(self.current(GITHUB_RUN_ID="101")["head"], HEAD)
                self.post("failure", run_id="101")
                self.assertEqual(self.latest()["state"], "failure")

    def test_bad_identity_and_api_errors_leave_no_outputs(self):
        self.assertEqual(self.shell("scope", "resolve", HEAD_REPO_ID="3"), {"batches": "[]"})
        self.assertEqual(self.shell("scope", "mark", HEAD="malformed", fail=True), {})
        self.assertEqual(self.shell("scope", "mark", NUMBER="0", fail=True), {})
        self.assertEqual(self.current(EXPECTED_HEAD="malformed", fail=True), {})
        self.move_fork()
        self.update(fail_api="pulls")
        self.assertEqual(self.current(fail=True), {})
        self.update(fail_api=f"commits/{HEAD}/status?per_page=100")
        self.assertEqual(self.current(fail=True), {})
        self.assertEqual(self.shell("scope-verdict", "post", STATE="success", DESCRIPTION="Verdict", fail=True), {})
        self.assertEqual(self.data()["posts"], [])

    def test_final_write_requires_a_marker_and_validates_the_verdict(self):
        self.post("success")
        self.assertEqual(self.data()["posts"], [])
        self.mark()
        self.post("unexpected")
        self.assertEqual(self.latest()["state"], "error")

        self.mark("101")
        self.shell("scope-verdict", "post", GITHUB_RUN_ID="101",
                   STATE="failure", DESCRIPTION="\n\ttest" * 50)
        self.assertEqual(self.latest()["description"], "test" * 35)

    def test_backfill_keeps_independent_batches_and_has_no_prequeue_marker(self):
        pulls = [pull(number, HEAD, "topic") for number in range(1, 302)]
        self.update(open=[pulls[i:i+100] for i in range(0, len(pulls), 100)])
        output = self.shell("scope", "resolve", EVENT="schedule", WORKFLOW=".github/workflows/bump.yml",
                            HEAD_BRANCH="main", HEAD_REPO_ID="1")
        self.assertEqual(set(output), {"batches"})
        batches = [json.loads(batch["pulls"]) for batch in json.loads(output["batches"])]
        self.assertEqual([len(batch) for batch in batches], [100, 100, 100, 1])

    def test_workflow_runner_dependencies_keep_the_marker_outside_the_queue(self):
        publisher = (WORKFLOWS / "scope.yml").read_text()
        verdict = (WORKFLOWS / "scope-verdict.yml").read_text()
        self.assertNotIn("\nconcurrency:", publisher)
        self.assertIn("needs: [resolve, mark]", publisher)
        self.assertIn("needs.mark.result == 'success'", publisher)
        self.assertIn("if: inputs.backfill && needs.current.outputs.head != ''", verdict)
        self.assertIn("needs: [current, pending]", verdict)
        self.assertIn("needs.pending.result == 'success'", verdict)
        self.assertIn("needs.read.result != 'skipped'", verdict)


if __name__ == "__main__":
    if Path(sys.argv[0]).name == "gh":
        fake_gh(sys.argv[1:])
    else:
        unittest.main()
