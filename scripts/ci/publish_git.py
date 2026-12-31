"""The publish stage's git half: the gate-paths grammar, the default-branch
snapshot, head objects, and each head's verdict, all read as git objects.

Nothing here runs or imports a file from a checked-out tree; a pull
request's content arrives only as commits `git log` lists.
"""
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

if __package__:
    # pylint: disable-next=relative-beyond-top-level
    from .gate_base_freshness import GateError, fetch_branch, git
    # pylint: disable-next=relative-beyond-top-level
    from .freshness_reach import wide_names
    # pylint: disable-next=relative-beyond-top-level
    from .freshness_retry import retry
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gate_base_freshness import GateError, fetch_branch, git
    from freshness_reach import wide_names
    from freshness_retry import retry

__all__ = ("GateError", "GatePaths", "Verdict", "parse_gate_paths", "uncovered",
           "fetch_snapshot", "fetch_heads", "verdict", "stale_summary", "ordering", "blob", "git")

WORKFLOW_DIR = ".github/workflows"
# GitHub's output.summary limit, in characters (docs.github.com/en/rest/checks/runs).
SUMMARY_LIMIT = 65535
# claudit's references_from_workflows token: one leading dot, never the dot inside `3.13`.
TOKEN = re.compile(r"(?<![\w.-])\.?[A-Za-z0-9_][A-Za-z0-9_./-]*")


class GatePaths(NamedTuple):
    dirs: tuple
    exacts: tuple

    @property
    def entries(self):
        return len(self.dirs) + len(self.exacts)

    def matches(self, path):
        return path in self.exacts or any(path.startswith(d + "/") for d in self.dirs)


class Verdict(NamedTuple):
    conclusion: str
    title: str
    summary: str
    stale: bool


def parse_gate_paths(text):
    dirs, exacts = [], []
    for entry in (line.strip() for line in text.splitlines()):
        if not entry:
            continue
        path = entry[:-3] if entry.endswith("/**") else entry
        parts = path.split("/")
        if set("*?[") & set(path) or any(part in ("", ".", "..") for part in parts):
            raise GateError(f"gate-paths entry {entry!r} is neither <dir>/** nor an exact "
                            "repository path")
        (exacts if path == entry else dirs).append(path)
    if not dirs and not exacts:
        raise GateError("gate-paths names no entry")
    return GatePaths(tuple(dirs), tuple(exacts))


def _run(root, *arguments, env=None):
    return subprocess.run(("git", "-C", str(root)) + arguments, capture_output=True,
                          check=False, env=env)


def fetch_snapshot(root, default, gate):
    """(snapshot sha, tracked paths) of the default branch as origin holds it now."""
    fetch_branch(root, default)
    snapshot = git(root, "rev-parse", "--verify", f"refs/remotes/origin/{default}^{{commit}}",
                   what=f"resolve origin/{default}").strip()
    tree = set(git(root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", snapshot,
                   what=f"list {default}'s tree").split("\0")) - {""}
    for path in gate.exacts:
        if path not in tree:
            raise GateError(f"gate-paths entry {path!r} names no file in {default} "
                            f"{snapshot[:12]}")
    return snapshot, tree


def uncovered(root, snapshot, tree, gate, exempt):
    """Workflow tokens naming a tracked file or directory that gate-paths and exempt miss."""
    directories = {path.rsplit("/", depth)[0] for path in tree
                   for depth in range(1, path.count("/") + 1)}
    found = set()
    for path in sorted(tree):
        if path.rpartition("/")[0] == WORKFLOW_DIR and path.endswith((".yml", ".yaml")):
            text = git(root, "cat-file", "blob", f"{snapshot}:{path}", what=f"read {path}")
            for line in text.splitlines():
                if line.strip() and not line.strip().startswith("#"):
                    found.update(token for token in TOKEN.findall(line) + wide_names(line)
                                 if token in tree or token in directories)
    return sorted(token for token in found
                  if token not in exempt and token not in gate.dirs and not gate.matches(token))


def fetch_heads(root, heads, repository):
    """Fetch absent heads: from origin, or a fork's anonymous HTTPS URL."""
    remotes = {}
    for head in heads:
        if _run(root, "cat-file", "-e", f"{head.sha}^{{commit}}").returncode:
            remote = "origin" if head.repo == repository else f"https://github.com/{head.repo}"
            remotes.setdefault(remote, []).append(head.sha)
    for remote, shas in remotes.items():
        try:
            retry(lambda remote=remote, shas=shas: _fetch_heads(root, remote, shas),
                  f"fetch {remote} heads", GateError)
        except GateError as error:
            print(f"fetching {remote} heads failed; they will compare unreadable")
            print(f"  {error}")


def _fetch_heads(root, remote, shas):
    done = _run(root, "fetch", "--no-tags", "--quiet", remote, *shas,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if done.returncode:
        raise GateError(done.stderr.decode("utf-8", "replace").strip()
                        or f"git exited {done.returncode}")


def verdict(root, gate, default, snapshot, head, exempt=lambda sha, paths: False):
    stamp = f"{default} {snapshot}"
    # -z and \x01 keep an odd path whole; --no-renames lists the old path.
    done = _run(root, "log", "-m", "-z", "--no-renames", "--name-only", "--format=%x01%H",
                snapshot, f"^{head}")
    if done.returncode:
        cause = done.stderr.decode("utf-8", "replace").strip() or f"git exited {done.returncode}"
        return Verdict("failure", "gate freshness could not be computed",
                       f"`git log {snapshot[:12]} ^{head[:12]}` failed: {cause}\n"
                       "A compare that cannot be read is not evidence of freshness.\n"
                       f"{stamp}", False)
    hits = {}
    for chunk in done.stdout.decode("utf-8", "replace").split("\x01")[1:]:
        sha, _, names = chunk.partition("\0")
        for path in names.removeprefix("\n").split("\0"):
            if path and gate.matches(path) and path not in hits.get(sha, ()):
                hits.setdefault(sha, []).append(path)
    hits = {sha: paths for sha, paths in hits.items() if not exempt(sha, paths)}
    if not hits:
        return Verdict("success", f"Fresh against {default} {snapshot[:12]}",
                       f"No commit on {default} that this head lacks touches a gate path.\n"
                       f"{stamp}", False)
    first, paths = next(iter(hits.items()))
    return Verdict("failure", f"Stale against {default} {snapshot[:12]}: {first[:12]} touches "
                   f"{paths[0]}", stale_summary(hits, default, snapshot), True)


def stale_summary(hits, default, snapshot):
    """Stale lines that fit SUMMARY_LIMIT, a count of the rest, the stamp last."""
    lines = [f"{sha[:12]} touches {', '.join(touched)}" for sha, touched in hits.items()]
    tail = f"\nRebase onto {default} so the head contains every gate-defining commit.\n" \
           f"{default} {snapshot}"
    if len("\n".join(lines)) + len(tail) <= SUMMARY_LIMIT:
        return "\n".join(lines) + tail
    kept, used = [], 0
    for line in lines:
        rest = f"{len(lines) - len(kept) - 1} more stale commit(s) not listed"
        if used + len(line) + 1 + len(rest) + len(tail) > SUMMARY_LIMIT:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(kept + [f"{len(lines) - len(kept)} more stale commit(s) not listed"]) + tail


def ordering(root, stamp, snapshot):
    """True when stamp is snapshot or its ancestor, False when not, None when git cannot say."""
    return {0: True, 1: False}.get(
        _run(root, "merge-base", "--is-ancestor", stamp, snapshot).returncode)


def blob(root, snapshot, path):
    done = _run(root, "cat-file", "blob", f"{snapshot}:{path}")
    if done.returncode:
        raise GateError(f"cannot read {path} at {snapshot[:12]}: "
                        f"{done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout
