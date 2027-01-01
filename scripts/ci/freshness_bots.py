"""bot-paths: a commit whose author email lists every gate path it touches is exempt when GitHub's
repository activity holds a `push` moving the default branch from its one parent to it. A pull
request lands as a pr_merge, so its commits never qualify, whatever author they name; README.md
names what this cannot see. The ratchets' RECORDS need no entry when a commit by BOT changes
nothing else, gate path or not."""
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

if __package__:
    # pylint: disable-next=relative-beyond-top-level
    from .freshness_workflows import GateError
    # pylint: disable-next=relative-beyond-top-level
    from .publish_github import FAILURES, NO_CACHE, REPOSITORY, ApiError, retry
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from freshness_workflows import GateError
    from publish_github import FAILURES, NO_CACHE, REPOSITORY, ApiError, retry

# shortcut: searches the newest 1000 pushes; raise it if a bot's commits age past them.
PAGES = 10
BOT = "41898282+github-actions[bot]@users.noreply.github.com"
RECORDS = frozenset((".github/ci-thresholds.json", ".github/comment-share.json",
                     ".github/size-baseline.json", ".github/test-times.json",
                     "pyright-baseline.json"))
NEXT = re.compile(r'<([^>]*)>;\s*rel="next"')


def parse_bots(text):
    bots = {}
    for line in text.splitlines():
        fields = line.split(None, 1)
        if not fields:
            continue
        if len(fields) != 2 or "@" not in fields[0]:
            raise GateError(f"bot-paths entry {line.strip()!r} is not `<author email> <path>`")
        bots.setdefault(fields[0], set()).add(fields[1].strip())
    return {email: frozenset(paths) for email, paths in bots.items()}


class Bots:
    def __init__(self, bots, repository, branch, gh, git):
        if bots and not REPOSITORY.fullmatch(repository):
            raise GateError(f"GITHUB_REPOSITORY {repository!r} is not owner/name")
        self.bots, self.gh, self.git = bots, gh, git
        self.endpoint = (f"repos/{repository}/activity?ref="
                         f"{quote(f'refs/heads/{branch}', safe='')}&activity_type=push"
                         "&per_page=100")
        self.pushed, self.cursor, self.pages = set(), "", 0

    def exempt(self, sha, touched):
        parents, _, author = self.git("show", "-s", "--format=%P%x00%ae", sha,
                                      what=f"read commit {sha}").strip().partition("\0")
        listed, parents = self.bots.get(author, frozenset()), parents.split()
        mine = set(touched) <= listed or (author == BOT
                                          and self.changed(sha) <= RECORDS | listed)
        return mine and len(parents) == 1 and self.attested(parents[0], sha)

    def changed(self, sha):
        return set(self.git("diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                            "--name-only", sha, what=f"list the files of {sha}").split("\0")[:-1])

    def attested(self, parent, sha):
        while (parent, sha) not in self.pushed and self.cursor is not None \
                and self.pages < PAGES:
            self.pages += 1
            try:
                self.cursor = self._page()
            except GateError as error:
                print(f"bot-paths: {error}; {sha[:12]} counts as stale")
                self.cursor = None
        return (parent, sha) in self.pushed

    def _page(self):
        endpoint = self.endpoint + (f"&after={quote(self.cursor, safe='')}" if self.cursor
                                    else "")

        def attempt():
            done = self.gh(["api", "-i", endpoint, "-H", NO_CACHE])
            if done.returncode:
                raise ApiError(done.stderr.decode("utf-8", "replace").strip()
                               or f"gh exited {done.returncode}")
            headers, body = re.split(r"\r?\n\r?\n", done.stdout.decode("utf-8", "replace"),
                                     maxsplit=1)
            return headers, json.loads(body)
        try:
            headers, entries = retry(attempt, "read the push activity", FAILURES)
        except FAILURES as error:
            raise GateError(f"cannot read the push activity: {error}") from error
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise GateError("the push activity is not a list of objects")
        self.pushed.update((entry.get("before"), entry.get("after")) for entry in entries
                           if entry.get("activity_type") == "push")
        link = NEXT.search(headers)
        cursor = parse_qs(urlsplit(link.group(1)).query).get("after") if link else None
        return cursor[0] if cursor else None
