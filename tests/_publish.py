"""Fixtures for the publish suites: real git repositories behind a bare origin,
and a `gh` double that answers only the calls a test models and records each."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import _util

ROOT = Path(__file__).resolve().parents[1]
REPO, FORK = 'owner/repo', 'someone/fork'
WORKFLOW = '.github/workflows/gate-freshness.yml'
WORKFLOW_TEXT = ('name: gate freshness\non: push\njobs:\n  publish:\n    steps:\n'
                 '      - run: python3 scripts/ci/gate.py --config setup.cfg\n')
GATE = '.github/workflows/**\nscripts/ci/**\nsetup.cfg\n'
EXTERNAL = 'Nitjsefnie-Actions/freshness/publish'
DETAILS = f'https://github.com/{REPO}/actions/runs/77'
FAIL = 'gh fails this call'
MISSING = 'gh answers this call 404'


class Seq(list):
    """Answers consumed one per call, in order; a call past the last is unmodeled."""


class Call(NamedTuple):
    method: str
    endpoint: str
    headers: tuple
    flags: frozenset
    body: object


class Gh:
    def __init__(self, answers):
        self.answers, self.calls = dict(answers), []

    def __call__(self, args, stdin=None):
        assert args[0] == 'api', args
        method, headers, flags, endpoint, rest = 'GET', [], set(), None, list(args[1:])
        while rest:
            arg = rest.pop(0)
            if arg == '-H':
                headers.append(rest.pop(0))
            elif arg == '-X':
                method = rest.pop(0)
            elif arg == '--input' and rest.pop(0) == '-':
                flags.add(arg)
            elif arg in ('--paginate', '--slurp', '-i'):
                flags.add(arg)
            elif endpoint is None and not arg.startswith('-'):
                endpoint = arg
            else:
                raise AssertionError(f'unmodeled gh argument {arg!r} in {args}')
        assert '--slurp' not in flags or '--paginate' in flags, args
        assert ('--input' in flags) == (stdin is not None), args
        self.calls.append(Call(method, str(endpoint), tuple(headers), frozenset(flags),
                               json.loads(stdin) if stdin else None))
        if (method, endpoint) not in self.answers:
            raise AssertionError(f'unmodeled gh call {method} {endpoint}')
        answer = self.answers[method, endpoint]
        if isinstance(answer, Seq):
            assert answer, f'no answer left for {method} {endpoint}'
            answer = answer.pop(0)
        if isinstance(answer, OSError):
            raise answer
        if answer in (FAIL, MISSING):
            return subprocess.CompletedProcess(args, 1, b'', b'HTTP 502: Bad Gateway'
                                               if answer == FAIL else b'gh: Not Found (HTTP 404)')
        out = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return subprocess.CompletedProcess(args, 0, out, b'')

    def writes(self):
        return [(call.method, call.endpoint, call.body) for call in self.calls
                if call.method != 'GET']


def pulls(base='main'):
    return 'GET', f'repos/{REPO}/pulls?state=open&base={base}&per_page=100'


def pull(number):
    return 'GET', f'repos/{REPO}/pulls/{number}'


def checks(sha):
    return ('GET', f'repos/{REPO}/commits/{sha}/check-runs?check_name=gate%20freshness'
                   '&filter=all&per_page=100')


def runs(sha):
    return ('GET', f'repos/{REPO}/actions/runs?event=pull_request_target&status=completed'
                   f'&head_sha={sha}&per_page=100')


def pull_obj(number, sha, ref, repo=REPO):
    return {'number': number, 'head': {'sha': sha, 'ref': ref, 'repo': {'full_name': repo}},
            'base': {'ref': 'main'}}


def head_of(sha):
    return {'number': 1, 'head': {'sha': sha}}


def check(ident, conclusion: 'str | None' = 'success', status='completed', external_id=EXTERNAL,
          summary=None, slug='github-actions'):
    return {'id': ident, 'name': 'gate freshness', 'status': status, 'conclusion': conclusion,
            'external_id': external_id, 'output': {'title': None, 'summary': summary},
            'app': {'slug': slug}}


def run_obj(ident, sha, ref, repo=REPO, path=WORKFLOW, event='pull_request_target', days=0.0):
    created = datetime.now(timezone.utc) - timedelta(days=days)
    return {'id': ident, 'event': event, 'status': 'completed', 'head_sha': sha,
            'head_branch': ref, 'path': path, 'head_repository': {'full_name': repo},
            'created_at': created.strftime('%Y-%m-%dT%H:%M:%SZ')}


def push_event(ref='refs/heads/main'):
    return {'ref': ref, 'repository': {'default_branch': 'main'}}


def pr_event(number, sha, ref, repo=REPO, base='main'):
    return {'repository': {'default_branch': 'main'},
            'pull_request': {**pull_obj(number, sha, ref, repo), 'base': {'ref': base}}}


def load():
    return _util.load(ROOT / 'scripts/ci/publish_freshness.py', 'publish_freshness')


def git(cwd, *arguments):
    return subprocess.run(['git', '-C', str(cwd), *arguments], check=True,
                          capture_output=True, text=True).stdout.strip()


def _clone(source, target, *options):
    subprocess.run(['git', 'clone', '--quiet', *options, str(source), str(target)],
                   check=True, capture_output=True)
    # Identity by per-repo config, never by flags or environment, as the repository's own.
    for key, value in (('user.name', 'fixture'), ('user.email', 'fixture@example.com'),
                       ('commit.gpgsign', 'false')):
        git(target, 'config', key, value)
    return Path(target)


class World:
    """origin.git, an author clone that commits and pushes, and the runner's checkout."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.origin = self.tmp / 'origin.git'
        git(self.tmp, 'init', '--quiet', '--bare', '-b', 'main', str(self.origin))
        self.author = _clone(self.origin, self.tmp / 'author')
        self.base = self.commit('main', 'seed', {WORKFLOW: WORKFLOW_TEXT, 'README.md': '#\n',
                                                 'scripts/ci/gate.py': 'pass\n',
                                                 'setup.cfg': '[x]\n'})
        self.checkout = self.tmp / 'checkout'

    def commit(self, branch, subject, files, deletes=(), remote='origin', start='main'):
        """Commit on branch (made at start when new) and push it; returns the commit."""
        if git(self.author, 'symbolic-ref', '--short', 'HEAD') == branch:
            pass
        elif git(self.author, 'branch', '--list', branch):
            git(self.author, 'checkout', '--quiet', branch)
        else:
            git(self.author, 'checkout', '--quiet', '-b', branch, start)
        for relative, text in files.items():
            path = self.author / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8', newline='\n')
        if files:
            git(self.author, 'add', '--', *files)
        if deletes:
            git(self.author, 'rm', '--quiet', '--', *deletes)
        git(self.author, 'commit', '--quiet', '--allow-empty', '-m', subject)
        git(self.author, 'push', '--quiet', remote, f'HEAD:refs/heads/{branch}')
        return git(self.author, 'rev-parse', 'HEAD')

    def fork(self):
        fork = self.tmp / 'forks' / FORK
        git(self.tmp, 'clone', '--quiet', '--bare', str(self.origin), str(fork))
        git(self.author, 'remote', 'add', 'fork', str(fork))
        return fork

    def clone_checkout(self, shallow=True):
        """The runner's checkout: the default branch alone, one commit deep."""
        options = ['--depth', '1'] if shallow else []
        _clone(self.origin.as_uri(), self.checkout, '--single-branch', '--branch', 'main',
               *options)
        git(self.checkout, 'config', f'url.{(self.tmp / "forks").as_uri()}/.insteadOf',
            'https://github.com/')
        return self.checkout


class Result(NamedTuple):
    code: int
    out: list
    err: list
    summary: 'str | None'
    pauses: list


def run(world, monkeypatch, capsys, gh, event='push', payload=None, environ=None, on_pause=None,
        **inputs):
    """Drive main() in-process as publish/action.yml's step does; inputs are FRESHNESS_*."""
    event_file, summary = world.tmp / 'event.json', world.tmp / 'summary.md'
    payload = payload or push_event()
    event_file.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                          encoding='utf-8')
    environment = {'GITHUB_EVENT_NAME': event, 'GITHUB_EVENT_PATH': str(event_file),
                   'GITHUB_REPOSITORY': REPO, 'GITHUB_REF': 'refs/pull/1/merge',
                   'GITHUB_WORKFLOW_REF': f'{REPO}/{WORKFLOW}@refs/heads/main',
                   'GITHUB_SHA': (git(world.checkout, 'rev-parse', 'HEAD')
                                  if world.checkout.exists() else None),
                   'GITHUB_SERVER_URL': 'https://github.com', 'GITHUB_RUN_ID': '77',
                   'GITHUB_STEP_SUMMARY': str(summary), 'FRESHNESS_GATE_PATHS': GATE}
    for name in [name for name in os.environ if name.startswith('FRESHNESS_')]:
        monkeypatch.delenv(name)
    named = {f'FRESHNESS_{key.upper()}': value for key, value in inputs.items()}
    for name, value in {**environment, **(environ or {}), **named}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    capsys.readouterr()
    module, pauses = load(), []

    def sleep(seconds):
        """The retry helper's pause, recorded rather than slept; on_pause cures the fault."""
        pauses.append(seconds)
        if on_pause:
            on_pause()
    retrying = sys.modules['freshness_retry']
    monkeypatch.setattr(retrying, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: 0.0))
    monkeypatch.setitem(retrying.BUDGET, 'left', 120.0)
    code = module.main(['publish_freshness.py', '--root', str(world.checkout)], gh=gh)
    captured = capsys.readouterr()
    return Result(code, captured.out.splitlines(), captured.err.splitlines(),
                  summary.read_text(encoding='utf-8') if summary.exists() else None, pauses)
