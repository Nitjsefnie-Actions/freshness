"""The publish stage's GitHub half. Every call is `gh api`: each read carries
Cache-Control: no-cache, each list is paginated, and a call failing transiently
is retried (freshness_retry.py).
"""
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

if __package__:
    # pylint: disable-next=relative-beyond-top-level
    from .freshness_retry import retry
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from freshness_retry import retry

NAME = "gate freshness"
RETIRED = "superseded gate freshness"
APP = "github-actions"
NO_CACHE = "Cache-Control: no-cache"
GH = ("gh",)
SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")


class ApiError(Exception):
    """A GitHub read that could not be made or did not have the documented shape."""


FAILURES = (OSError, ValueError, subprocess.SubprocessError, ApiError)


def run_gh(args, stdin=None):
    return subprocess.run([*GH, *args], input=stdin, capture_output=True, timeout=120,
                          check=False)


def repository_name(value, what):
    if not isinstance(value, str) or not REPOSITORY.fullmatch(value) \
            or value.split("/")[1] in (".", ".."):
        raise ApiError(f"{what} {value!r} is not owner/name")
    return value


def commit_sha(value, what):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ApiError(f"{what} {value!r} is not 40 lowercase hex")
    return value


def pull_number(value):
    if type(value) is not int or value < 1:
        raise ApiError(f"pull request number {value!r} is not a positive integer")
    return value


def _naive(text):
    """True unless text is an ISO 8601 time with an offset, as GitHub writes created_at."""
    try:
        return datetime.fromisoformat(text).utcoffset() is None
    except ValueError:
        return True


class GitHub:
    def __init__(self, repository, gh=run_gh, dry_run=False):
        self.repository, self.gh, self.dry_run = repository, gh, dry_run
        self.failed = []

    def read(self, endpoint, *, listing=False):
        args = ["api", f"repos/{self.repository}/{endpoint}", "-H", NO_CACHE]
        args += ["--paginate", "--slurp"] if listing else []

        def attempt():
            done = self.gh(args)
            if done.returncode:
                raise ApiError(done.stderr.decode("utf-8", "replace").strip()
                               or f"gh exited {done.returncode}")
            return json.loads(done.stdout)
        try:
            return retry(attempt, f"read {endpoint}", FAILURES)
        except FAILURES as error:
            raise ApiError(f"cannot read {endpoint}: {error}") from error

    def write(self, method, endpoint, body=None, landed=None):
        """True once the write lands; False when it fails, which fails the run at its end.

        Before each retry, landed() says whether a write whose answer was lost landed.
        """
        args = ["api", "-X", method, f"repos/{self.repository}/{endpoint}"]
        args += [] if body is None else ["--input", "-"]
        if self.dry_run:
            print(f"dry run: would {method} {endpoint}")
            return True
        retrying = []

        def attempt():
            if retrying and landed is not None and landed():
                return
            retrying.append(True)
            done = self.gh(args, None if body is None else json.dumps(body).encode())
            if done.returncode:
                raise ApiError(done.stderr.decode("utf-8", "replace").strip()
                               or f"gh exited {done.returncode}")
        try:
            retry(attempt, f"{method} {endpoint}", FAILURES)
            return True
        except FAILURES as error:
            print(f"{method} {endpoint} failed: {error}")
        self.failed.append(f"{method} {endpoint}")
        return False

    def pages(self, endpoint, key):
        """Every entry of a paginated list; key names a page object's list, None a bare list."""
        pages = self.read(endpoint, listing=True)
        if not isinstance(pages, list):
            raise ApiError(f"{endpoint} is not a list of objects")
        try:
            lists = [page if key is None else page[key] for page in pages]
        except (KeyError, TypeError) as error:
            raise ApiError(f"{endpoint} lacks {key!r}: {error!r}") from error
        if not all(isinstance(items, list) and all(isinstance(item, dict) for item in items)
                   for items in lists):
            raise ApiError(f"{endpoint} is not a list of objects")
        return [item for items in lists for item in items]

    def head_sha(self, number):
        try:
            return commit_sha(self.read(f"pulls/{number}")["head"]["sha"], "head sha")
        except (KeyError, TypeError) as error:
            raise ApiError(f"pulls/{number} has no head sha: {error!r}") from error

    def open_pulls(self, default):
        return self.pages(f"pulls?state=open&base={quote(default, safe='')}&per_page=100",
                          None)

    def checks(self, sha):
        """This head's `gate freshness` checks of the github-actions app, in every suite."""
        endpoint = f"commits/{sha}/check-runs?check_name={quote(NAME)}&filter=all&per_page=100"
        runs = self.pages(endpoint, "check_runs")
        for run in runs:
            if type(run.get("id")) is not int or not isinstance(run.get("status"), str):
                raise ApiError(f"{endpoint} lists a check without an integer id and a status")
        return [run for run in runs if run.get("name") == NAME
                and isinstance(run.get("app"), dict) and run["app"].get("slug") == APP]

    def event_runs(self, head, path):
        """The head's completed pull_request_target runs of the workflow at path."""
        endpoint = (f"actions/runs?event=pull_request_target&status=completed"
                    f"&head_sha={head.sha}&per_page=100")
        try:
            runs = [run for run in self.pages(endpoint, "workflow_runs")
                    if run["event"] == "pull_request_target" and run["status"] == "completed"
                    and run["head_sha"] == head.sha and run["head_branch"] == head.ref
                    and run["path"] == path
                    and run["head_repository"]["full_name"] == head.repo]
        except (KeyError, TypeError) as error:
            raise ApiError(f"{endpoint} is malformed: {error!r}") from error
        for run in runs:
            if type(run.get("id")) is not int:
                raise ApiError(f"{endpoint} lists a run without an integer id")
            if not isinstance(run.get("created_at"), str) or _naive(run["created_at"]):
                raise ApiError(f"{endpoint} lists a run without a created_at time")
        return runs
