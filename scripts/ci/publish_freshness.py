#!/usr/bin/env python3
"""Publish a `gate freshness` check run on open pull-request heads.

A head is stale when the default branch holds a commit the head lacks that
changes a path the gate-paths input names. A push to the default branch
compares every open head: a fresh head or one already red is kept, and any
other gets its newest completed pull_request_target run of the calling
workflow re-run, which publishes; a head with no such run, or whose run is
past GitHub's 30-day re-run limit, gets the push run's verdict written as an
event run writes it. A pull_request_target event on the default branch fails
the step unless its own head's verdict is green and every write landed, and
is red when the run's commit holds another copy of the calling workflow than
the snapshot (a re-run applying an outdated definition). It writes that verdict
to the head's newest completed check run carrying external-id, unless that
check is stamped newer or is an unstamped red against a green verdict, and
creates one only on a head with no `gate freshness` check, or on a push for a
head that cannot be re-run. It writes nothing, and an event run fails, when
the stamp cannot be ordered or a GitHub API read fails, and writes nothing
and exits 0 when the head moved. Every other event fails, publishing nothing.
Inputs arrive as FRESHNESS_* variables from publish/action.yml and event
values from GITHUB_EVENT_PATH alone.

    scripts/ci/publish_freshness.py [--root DIR]
"""
import functools
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

if __package__:
    # pylint: disable-next=relative-beyond-top-level
    from .publish_git import (GateError, GatePaths, Verdict, blob, fetch_heads, fetch_snapshot,
                              git, ordering, parse_gate_paths, uncovered, verdict)
    # pylint: disable-next=relative-beyond-top-level
    from .publish_github import (NAME, RETIRED, ApiError, GitHub, commit_sha, pull_number,
                                 repository_name, run_gh)
    # pylint: disable-next=relative-beyond-top-level
    from .freshness_bots import PAGES, Bots, parse_bots
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from publish_git import (GateError, GatePaths, Verdict, blob, fetch_heads, fetch_snapshot,
                             git, ordering, parse_gate_paths, uncovered, verdict)
    from publish_github import (NAME, RETIRED, ApiError, GitHub, commit_sha, pull_number,
                                repository_name, run_gh)
    from freshness_bots import PAGES, Bots, parse_bots

EXTERNAL_ID = "Nitjsefnie-Actions/freshness/publish"
# The PR list, then per head three revalidations, the check listing, the runs
# listing, the re-run POST or the carrier write and its retry, and two in reserve.
CALLS_PER_HEAD = 9
# GitHub re-runs a run only within 30 days (docs: "Re-running workflows and jobs").
RERUN_LIMIT = timedelta(days=30)


class NotDefault(Exception):
    """A run on anything but the default branch, which must fail without a write."""


class Head(NamedTuple):
    number: int
    sha: str
    repo: str
    ref: str


class Outcome(NamedTuple):
    head: Head
    kind: str
    verdict: Verdict | None


def parse_head(pull):
    try:
        head = pull["head"]
        repo = head["repo"]["full_name"] if isinstance(head["repo"], dict) else head["repo"]
        if not isinstance(head["ref"], str) or not head["ref"]:
            raise ApiError(f"head ref {head['ref']!r} is not a branch name")
        return Head(pull_number(pull["number"]), commit_sha(head["sha"], "head sha"),
                    repository_name(repo, "head repository"), head["ref"])
    except (KeyError, TypeError) as error:
        raise ApiError(f"the pull request lacks {error!r}") from error


def flag(env, name, label):
    value = env.get(name, "false")
    if value not in ("true", "false"):
        raise GateError(f"{label} {value!r} is neither true nor false")
    return value == "true"


def route(env):
    """(default branch, the event's head or None for all heads); NotDefault for any other run."""
    try:
        payload = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        default = payload["repository"]["default_branch"]
        event = env.get("GITHUB_EVENT_NAME", "")
        if event == "push":
            ref = payload["ref"]
            ours = ref == f"refs/heads/{default}"
        elif event == "pull_request_target":
            ref = payload["pull_request"]["base"]["ref"]
            ours = ref == default
        else:
            ref, ours = env.get("GITHUB_REF", ""), False
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise GateError(f"cannot read the event file: {error!r}") from error
    if not isinstance(default, str) or not default:
        raise GateError(f"the event names no default branch: {default!r}")
    if not ours:
        raise NotDefault(f"gate freshness runs only for the default branch {default}; "
                         f"this run is {event} on {ref}")
    return default, parse_head(payload["pull_request"]) if event != "push" else None


def workflow_path(env, repository):
    ref = env.get("GITHUB_WORKFLOW_REF", "")
    path = ref.removeprefix(f"{repository}/").partition("@")[0]
    if not ref.startswith(f"{repository}/") or "@" not in ref \
            or not path.startswith(".github/workflows/") or ".." in path.split("/"):
        raise GateError(f"GITHUB_WORKFLOW_REF {ref!r} names no workflow of {repository}")
    return path


def stamp_of(check, default):
    output = check.get("output")
    summary = output.get("summary") if isinstance(output, dict) else None
    lines = summary.strip().splitlines() if isinstance(summary, str) else []
    found = re.fullmatch(rf"{re.escape(default)} ([0-9a-f]{{40}})", lines[-1]) if lines else None
    return found.group(1) if found else None


class Stage(NamedTuple):
    root: Path
    api: GitHub
    gate: GatePaths
    default: str
    snapshot: str
    external_id: str
    details_url: str
    workflow: str
    all_heads: bool
    redefined: bool
    bots: Bots

    def moved(self, head):
        if self.api.head_sha(head.number) == head.sha:
            return False
        print(f"head of pull request {head.number} moved; skipping")
        return True

    def publish(self, head):
        found = None
        try:
            if self.moved(head):
                return Outcome(head, "moved", None)
            found = verdict(self.root, self.gate, self.default, self.snapshot, head.sha,
                            self.bots.exempt)
            if self.redefined:
                found = Verdict("failure", f"Gate definition changed: {self.workflow} differs "
                                f"from {self.default} {self.snapshot[:12]}",
                                f"This run applies {self.workflow} as an older {self.default} "
                                "commit defined it, so its verdict is not evidence of freshness."
                                "\nPush to the pull request or reopen it to run the current "
                                f"definition.\n{self.default} {self.snapshot}", found.stale)
            kind = self.push(head, found) if self.all_heads else self.event(head, found)
            if self.api.dry_run:
                kind = {"written": "would-write", "reran": "would-rerun"}.get(kind, kind)
        except (ApiError, GateError) as error:
            print(f"pull request {head.number}: {error}")
            kind = "skipped" if self.all_heads else "error"
        return Outcome(head, kind, found)

    def event(self, head, found):
        return self.carry(head, found, self.api.checks(head.sha), defer=True)

    def owned(self, checks):
        return sorted((check for check in checks if check["status"] == "completed"
                       and check.get("external_id") == self.external_id),
                      key=lambda check: check["id"])

    def carry(self, head, found, checks, defer):
        """Rule 7's write; defer leaves a head with a job check of the name to that job."""
        owned = self.owned(checks)
        body = {"name": NAME, "status": "completed", "conclusion": found.conclusion,
                "details_url": self.details_url, "external_id": self.external_id,
                "output": {"title": found.title, "summary": found.summary}}
        if not owned:
            if self.moved(head):
                return "moved"
            if defer and checks:
                return "needs-run"
            written = self.api.write("POST", "check-runs", {**body, "head_sha": head.sha},
                                     landed=lambda: bool(self.owned(self.api.checks(head.sha))))
            return "written" if written else "write-failed"
        carrier = owned[-1]
        stamp = stamp_of(carrier, self.default)
        patch = ordering(self.root, stamp, self.snapshot) if stamp else not (
            carrier.get("conclusion") == "failure" and found.conclusion == "success")
        if patch is None:
            raise GateError(f"cannot order the carrier's stamp {stamp} against {self.default} "
                            f"{self.snapshot[:12]}; writing nothing")
        if self.moved(head):
            return "moved"
        written = patch and self.api.write("PATCH", f"check-runs/{carrier['id']}", body)
        for other in owned[:-1]:
            self.api.write("PATCH", f"check-runs/{other['id']}", {"name": RETIRED})
        return "written" if written else "write-failed" if patch else "kept"

    def push(self, head, found):
        if self.moved(head):
            return "moved"
        if found.conclusion == "success":
            return "kept"
        checks = self.api.checks(head.sha)
        if checks and max(checks, key=lambda check: check["id"]).get("conclusion") == "failure":
            return "kept"
        runs = self.api.event_runs(head, self.workflow)
        run = max(runs, key=lambda run: run["id"]) if runs else None
        if run is None:
            print(f"no completed pull_request_target run of {self.workflow} for this head")
        elif datetime.now(timezone.utc) - datetime.fromisoformat(run["created_at"]) \
                >= RERUN_LIMIT:
            print(f"run {run['id']} is past GitHub's 30-day re-run limit")
        else:
            if self.moved(head):
                return "moved"
            return "reran" if self.api.write("POST", f"actions/runs/{run['id']}/rerun") \
                else "write-failed"
        return self.carry(head, found, checks, defer=False)


def report(outcomes, listed, gate, default, summary_path):
    for outcome in outcomes:
        found, head = outcome.verdict, outcome.head
        print(f"#{head.number} {head.sha[:12]} {found.conclusion if found else 'none'} "
              f"{outcome.kind}: {found.title if found else 'no verdict'}")
    kinds = [outcome.kind for outcome in outcomes]
    red = [(outcome.head, outcome.verdict) for outcome in outcomes
           if outcome.verdict is not None and outcome.verdict.conclusion != "success"]
    stale = [(head, found) for head, found in red if found.stale]
    evaluated = sum(outcome.verdict is not None for outcome in outcomes)
    print(f"gate freshness: written {kinds.count('written')}, reran {kinds.count('reran')}, "
          f"kept {kinds.count('kept')}; evaluated {evaluated}/{listed} heads; "
          f"{gate.entries} gate-paths entries")
    if not summary_path:
        return
    lines = [f"{len(stale)} of {listed} open pull-request head(s) on {default} hold a "
             "gate-defining commit they lack", ""]
    lines += [f"- #{head.number} {head.sha[:12]}: {found.title}" for head, found in stale]
    lines += [f"- #{head.number} {head.sha[:12]}: could not be compared; the log names why"
              for head, found in red if not found.stale]
    if evaluated < listed:
        lines.append(f"{listed - evaluated} head(s) were not evaluated; the log says why.")
    elif not red:
        lines.append(f"Every open pull-request head on {default} is fresh.")
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def publish(root, env, gh):
    gate = parse_gate_paths(env.get("FRESHNESS_GATE_PATHS", ""))
    bots = parse_bots(env.get("FRESHNESS_BOT_PATHS", ""))
    budget = env.get("FRESHNESS_CALL_BUDGET", "1200")
    if not re.fullmatch(r"[1-9][0-9]*", budget):
        raise GateError(f"call-budget {budget!r} is not a positive integer")
    dry_run = flag(env, "FRESHNESS_DRY_RUN", "dry-run")
    coverage = flag(env, "FRESHNESS_CHECK_COVERAGE", "check-coverage")
    external_id = env.get("FRESHNESS_EXTERNAL_ID", EXTERNAL_ID)
    if not external_id.strip():
        raise GateError("external-id is empty")
    repository = repository_name(env.get("GITHUB_REPOSITORY"), "GITHUB_REPOSITORY")
    default, event_head = route(env)
    workflow = workflow_path(env, repository)
    snapshot, tree = fetch_snapshot(root, default, gate)
    redefined = event_head is not None and blob(root, snapshot, workflow) != blob(
        root, commit_sha(env.get("GITHUB_SHA"), "GITHUB_SHA"), workflow)
    if coverage:
        exempt = {line.split("#", 1)[0].strip()
                  for line in env.get("FRESHNESS_COVERAGE_EXEMPT", "").splitlines()} - {""}
        missing = uncovered(root, snapshot, tree, gate, exempt)
        for token in missing:
            print(f"gate-paths does not cover {token}, which a workflow names; add it to "
                  "gate-paths or coverage-exempt", file=sys.stderr)
        if missing:
            raise GateError(f"{len(missing)} workflow reference(s) uncovered; publishing nothing")
    api = GitHub(repository, gh, dry_run)
    heads, listed = ([event_head], 1) if event_head else ([], 0)
    for pull in () if event_head else api.open_pulls(default):
        listed += 1
        try:
            heads.append(parse_head(pull))
        except ApiError as error:
            print(f"dropping open pull request {pull.get('number')!r}: {error}")
    estimate = 1 + listed * CALLS_PER_HEAD + (PAGES if bots else 0)
    if estimate > int(budget):
        raise GateError(f"refusing to run -- {estimate} estimated calls "
                        f"exceed the budget of {budget}; publishing nothing")
    fetch_heads(root, heads, repository)
    details = (f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{repository}"
               f"/actions/runs/{env.get('GITHUB_RUN_ID', '')}")
    stage = Stage(root, api, gate, default, snapshot, external_id, details, workflow,
                  event_head is None, redefined,
                  Bots(bots, repository, default, gh, functools.partial(git, root)))
    outcomes = [stage.publish(head) for head in heads]
    report(outcomes, listed, gate, default,
           None if dry_run else env.get("GITHUB_STEP_SUMMARY"))
    if api.failed:
        print(f"gate freshness: writes failed: {', '.join(api.failed)}", file=sys.stderr)
        return 1
    own = outcomes[0] if event_head else None
    return int(own is not None and own.kind != "moved"
               and (own.kind == "error" or own.verdict is None
                    or own.verdict.conclusion != "success"))


def main(argv, gh=run_gh):
    rest = list(argv[1:])
    if rest and (len(rest) != 2 or rest[0] != "--root"):
        print("usage: publish_freshness.py [--root DIR]", file=sys.stderr)
        return 2
    try:
        return publish(Path(rest[1]) if rest else Path.cwd(), os.environ, gh)
    except NotDefault as refusal:
        print(refusal, file=sys.stderr)
    except (GateError, ApiError, OSError) as refusal:
        print(f"gate freshness: {refusal}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
