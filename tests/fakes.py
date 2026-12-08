"""Shared, importable test doubles (not a pytest plugin)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from gh_kanban_sync.transport import Response


@dataclass
class RecordedRequest:
    method: str
    url: str
    headers: dict = field(default_factory=dict)
    body: Optional[bytes] = None
    timeout: float = 20


class FakeTransport:
    """Queued responses; records every request. Fails loudly if over-consumed."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.requests: list[RecordedRequest] = []

    @property
    def call_count(self) -> int:
        return len(self.requests)

    def request(self, method, url, headers=None, body=None, timeout=20):
        self.requests.append(RecordedRequest(method, url, dict(headers or {}), body, timeout))
        if not self.responses:
            raise AssertionError("FakeTransport has no queued response for %s %s" % (method, url))
        response = self.responses.pop(0)
        if callable(response):
            return response(method, url, headers, body)
        return response


def json_response(status=200, data=None, headers=None) -> Response:
    body = json.dumps(data if data is not None else {}).encode("utf-8")
    merged = {"Content-Type": "application/json"}
    merged.update(headers or {})
    return Response(status=status, headers=merged, body=body)


def text_response(status=200, text="", headers=None) -> Response:
    return Response(status=status, headers=dict(headers or {}), body=text.encode("utf-8"))


class RecorderRunner:
    """Records argv+env and returns canned CompletedProcess results."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls: list[dict] = []

    @property
    def argvs(self):
        return [call["argv"] for call in self.calls]

    @staticmethod
    def _command(argv) -> str:
        if "--board" in argv:
            index = argv.index("--board")
            if index + 2 < len(argv):
                return argv[index + 2]
        if "kanban" in argv:
            index = argv.index("kanban")
            if index + 1 < len(argv):
                return argv[index + 1]
        return argv[0] if argv else ""

    def __call__(self, argv, env, timeout=None):
        command = self._command(argv)
        body = None
        if "--body-file" in argv:
            path = Path(argv[argv.index("--body-file") + 1])
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                body = None
        self.calls.append(
            {
                "argv": list(argv),
                "env": dict(env),
                "command": command,
                "body": body,
                "timeout": timeout,
            }
        )

        response = self.responses.get(command)
        if callable(response):
            response = response(argv, env)
        if response is None:
            if command == "create":
                response = (0, json.dumps({"id": "t_created"}), "")
            elif command == "show":
                response = (
                    0,
                    json.dumps({"task": {"id": argv[-2]}, "parents": []}),
                    "",
                )
            elif command == "list":
                response = (0, "[]", "")
            else:
                response = (0, "", "")
        if isinstance(response, subprocess.CompletedProcess):
            return response
        rc, stdout, stderr = response
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)


class FakeAuth:
    """Minimal AppAuth stand-in for GitHub client tests."""

    def __init__(self, tokens=("tok-1",), installation_id=12345):
        self.tokens = list(tokens)
        self.installation_id = installation_id
        self.token_calls = []
        self.invalidated = []

    def installation_token(self, installation_id):
        self.token_calls.append(installation_id)
        index = min(len(self.token_calls) - 1, len(self.tokens) - 1)
        return {"token": self.tokens[index], "expires_at": None}

    def invalidate(self, installation_id):
        self.invalidated.append(installation_id)

    def jwt(self):
        return "app.jwt.value"


class StatefulKanbanRunner:
    """A faithful-enough in-memory kanban for lifecycle state assertions.

    It models the CLI behaviours the engine relies on: idempotency keys resolve
    only non-archived cards, ``complete`` refuses triage, ``unblock`` restores
    ready, ``assign <id> none`` clears the assignee, ``reopen`` recovers a done
    card, ``reclaim`` kills a claimed run, and the core specify snippet moves
    triage -> ready. A dispatcher claim (see :meth:`claim`) sets the task to
    ``running`` with a live run and refuses ``assign`` with the CLI's real
    string until the run finishes or is reclaimed. Failures can be injected
    once per predicate.
    """

    def __init__(self, *, show_responses=None):
        self.tasks: dict[str, dict] = {}
        self.calls: list[dict] = []
        self.comments: list[dict] = []
        self.comments_by_card: dict[str, list[dict]] = {}
        self.show_responses = dict(show_responses or {})
        self._failures = []
        self._seq = 0
        self.claim_on_reopen = False

    @property
    def argvs(self):
        return [call["argv"] for call in self.calls]

    def seed(
        self,
        card_id,
        *,
        status="ready",
        assignee=None,
        title="",
        body="",
        idempotency_key=None,
        review_implementer=None,
        resume_status=None,
        reopen_status="ready",
        parents=(),
    ):
        self.tasks[card_id] = {
            "id": card_id,
            "title": title,
            "body": body,
            "status": status,
            "assignee": assignee,
            "idempotency_key": idempotency_key,
            "review_implementer": review_implementer,
            "resume_status": resume_status,
            "reopen_status": reopen_status,
            "runs": [],
            "claimed": False,
            "parents": list(parents),
        }
        return card_id

    def claim(self, card_id, *, assignee=None):
        """Model the dispatcher claiming a ready, assigned card.

        The real dispatcher only claims a ready card that already carries an
        assignee (``kanban.default_assignee``); a claim moves it to ``running``
        with a live run and a claim lock. Returns whether the claim happened.
        """
        task = self.tasks.get(card_id)
        if task is None or task.get("claimed"):
            return False
        if task["status"] not in ("ready", "todo"):
            return False
        if task.get("assignee") is None and assignee is None:
            return False
        if assignee is not None:
            task["assignee"] = assignee
        task["claimed"] = True
        task["status"] = "running"
        task["runs"] = [{"id": "run_claimed", "status": "running"}]
        task["claimed_body"] = task.get("body") or ""
        return True

    def finish_run(self, card_id, *, status="review"):
        """Model the worker finishing: no live run, card leaves ``running``."""
        task = self.tasks.get(card_id)
        if task is not None:
            task["claimed"] = False
            task["status"] = status
            task["runs"] = []
        return task

    def block_loop(self, card_id):
        """Model core ``_route_block`` at the recurrence limit: triage, keep assignee."""
        task = self.tasks.get(card_id)
        if task is not None:
            task["status"] = "triage"
        return task

    def fail_once(self, predicate, *, rc=1, stderr="injected failure"):
        """Inject one failure; *predicate* is ``fn(command, argv, runner)``."""
        self._failures.append(
            {"predicate": predicate, "rc": rc, "stderr": stderr}
        )

    def seed_comment(
        self,
        card_id,
        body,
        *,
        author="triager",
        created_at="2026-11-03T10:00:00Z",
    ):
        """Serve *body* from ``show --json`` for *card_id* (oldest first)."""
        self.comments_by_card.setdefault(card_id, []).append(
            {
                "author": author,
                "body": body,
                "created_at": created_at,
            }
        )
        return body

    @staticmethod
    def _command(argv) -> str:
        if "-c" in argv and "--board" not in argv:
            return "specify"
        if "--board" in argv:
            index = argv.index("--board")
            if index + 2 < len(argv):
                return argv[index + 2]
        if "kanban" in argv:
            index = argv.index("kanban")
            if index + 1 < len(argv):
                return argv[index + 1]
        return argv[0] if argv else ""

    @staticmethod
    def _value(argv, flag, default=None):
        if flag in argv:
            index = argv.index(flag)
            if index + 1 < len(argv):
                return argv[index + 1]
        return default

    def _new_id(self, title):
        self._seq += 1
        prefix = "t_triager" if title.startswith("triage ") else "t_issue"
        return "%s_%s" % (prefix, self._seq)

    def __call__(self, argv, env, timeout=None):
        command = self._command(argv)
        body = None
        if "--body-file" in argv:
            path = Path(argv[argv.index("--body-file") + 1])
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                body = None
        self.calls.append(
            {
                "argv": list(argv),
                "env": dict(env),
                "command": command,
                "body": body,
                "timeout": timeout,
            }
        )

        for failure in list(self._failures):
            if failure["predicate"](command, argv, self):
                self._failures.remove(failure)
                return subprocess.CompletedProcess(
                    argv, failure["rc"], "", failure["stderr"]
                )

        if command == "create":
            title = self._value(argv, "create", "")
            key = self._value(argv, "--idempotency-key")
            if key:
                for task in self.tasks.values():
                    if (
                        task["idempotency_key"] == key
                        and task["status"] != "archived"
                    ):
                        return subprocess.CompletedProcess(
                            argv, 0, json.dumps({"id": task["id"]}), ""
                        )
            card_id = self._new_id(title)
            self.tasks[card_id] = {
                "id": card_id,
                "title": title,
                "body": body or "",
                "status": "triage" if "--triage" in argv else "ready",
                "assignee": self._value(argv, "--assignee"),
                "idempotency_key": key,
            }
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"id": card_id}), ""
            )

        if command == "show":
            card_id = argv[-2]
            if card_id in self.show_responses:
                rc, stdout, stderr = self.show_responses[card_id]
                return subprocess.CompletedProcess(argv, rc, stdout, stderr)
            task = self.tasks.get(card_id)
            if task is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "no such task %s" % card_id
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "task": task,
                        "parents": list(task.get("parents") or []),
                        "runs": list(task.get("runs") or []),
                        "comments": list(
                            self.comments_by_card.get(card_id, [])
                        ),
                    }
                ),
                "",
            )

        if command == "specify":
            card_id = argv[-2]
            task = self.tasks.get(card_id)
            promoted = bool(task and task["status"] == "triage")
            if promoted:
                task["status"] = "ready"
            return subprocess.CompletedProcess(
                argv, 0, "promoted: %s" % promoted, ""
            )

        if command == "complete":
            card_id = argv[argv.index("complete") + 1]
            task = self.tasks.get(card_id)
            if task is None:
                return subprocess.CompletedProcess(argv, 1, "", "missing")
            if task["status"] == "triage":
                return subprocess.CompletedProcess(
                    argv, 1, "", "cannot complete a triage task"
                )
            task["status"] = "done"
            task["runs"] = []
            task["claimed"] = False
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "archive":
            card_id = argv[argv.index("archive") + 1]
            task = self.tasks.get(card_id)
            if task is not None:
                task["status"] = "archived"
                task["runs"] = []
                task["claimed"] = False
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "assign":
            card_id = argv[argv.index("assign") + 1]
            profile = argv[argv.index("assign") + 2]
            task = self.tasks.get(card_id)
            if task is not None and task.get("claimed"):
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    "",
                    "cannot reassign %s: currently running (claimed). "
                    "Wait for completion or reclaim the stale lock first."
                    % card_id,
                )
            if task is not None:
                task["assignee"] = None if profile == "none" else profile
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "edit":
            card_id = argv[argv.index("edit") + 1]
            task = self.tasks.get(card_id)
            if task is not None:
                title = self._value(argv, "--title")
                if title is not None:
                    task["title"] = title
                body = self._value(argv, "--body")
                if body is not None:
                    task["body"] = body
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "reopen":
            card_id = argv[argv.index("reopen") + 1]
            task = self.tasks.get(card_id)
            if task is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "no such task %s" % card_id
                )
            if task["status"] != "done":
                return subprocess.CompletedProcess(
                    argv, 1, "", "cannot reopen %s (not done)" % card_id
                )
            task["status"] = task.get("reopen_status") or "ready"
            task["runs"] = []
            task["claimed"] = False
            if self.claim_on_reopen:
                self.claim(card_id)
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "reclaim":
            card_id = argv[argv.index("reclaim") + 1]
            task = self.tasks.get(card_id)
            if task is None or not task.get("claimed"):
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    "",
                    "cannot reclaim %s (not running or unknown id)" % card_id,
                )
            task["claimed"] = False
            task["runs"] = [{"id": "run_claimed", "status": "cancelled"}]
            task["status"] = "ready"
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "unblock":
            card_id = argv[argv.index("unblock") + 1]
            task = self.tasks.get(card_id)
            if task is not None and task["status"] in ("blocked", "scheduled"):
                task["status"] = task.get("resume_status") or "ready"
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "promote":
            card_id = argv[argv.index("promote") + 1]
            task = self.tasks.get(card_id)
            if task is not None and task["status"] == "todo":
                task["status"] = "ready"
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "reopen-review":
            card_id = argv[argv.index("reopen-review") + 1]
            task = self.tasks.get(card_id)
            if task is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "no such task %s" % card_id
                )
            if task["status"] != "review":
                return subprocess.CompletedProcess(
                    argv, 1, "", "cannot reopen %s (not in review?)" % card_id
                )
            task["status"] = "ready"
            task["assignee"] = task.get("review_implementer") or task.get("assignee")
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "comment":
            card_id = argv[argv.index("comment") + 1]
            text = argv[argv.index("comment") + 2]
            self.comments.append({"card_id": card_id, "text": text})
            self.comments_by_card.setdefault(card_id, []).append(
                {
                    "author": "gh-sync",
                    "body": text,
                    "created_at": "2026-11-03T10:00:00Z",
                }
            )
            return subprocess.CompletedProcess(argv, 0, "", "")

        if command == "list":
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(list(self.tasks.values())), ""
            )

        return subprocess.CompletedProcess(argv, 0, "", "")


def load_fixture(name: str) -> Any:
    path = Path(__file__).resolve().parent / "fixtures" / name
    return json.loads(path.read_text(encoding="utf-8"))
