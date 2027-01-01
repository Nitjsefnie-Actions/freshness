"""bot-paths (scripts/ci/freshness_bots.py) in the root action: a lone push GitHub attests."""
import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_gate_base_freshness import (
    MOVED_GATE, ROOT, TESTS_YML, _commit, _config, _fixture, _git, _load)

BOT = '41898282+github-actions[bot]@users.noreply.github.com'
RECORDS = ['pyright-baseline.json'] + [f'.github/{name}.json' for name in (
    'ci-thresholds', 'comment-share', 'size-baseline', 'test-times')]
ACTIVITY = 'repos/owner/repo/activity?ref=refs%2Fheads%2Fmain&activity_type=push&per_page=100'


def _push_as(tmp, origin, email, files, merge=False):
    """Push one commit, a merge changing files when merge, to origin's main: (parent, sha)."""
    other = Path(tmp) / 'bot'
    _git(tmp, 'clone', str(origin), str(other))
    _config(other)
    _git(other, 'config', *(('committer.email', BOT) if email == 'committer' else
                            ('user.email', email)))
    if merge:
        _git(other, 'checkout', '-q', '-b', 'side')
        _commit(other, 'docs: a side note', {'notes.txt': 'n\n'})
        _git(other, 'checkout', '-q', 'main')
        _git(other, 'merge', '-q', '--no-ff', '--no-commit', 'side')
    _commit(other, 'chore(data): refresh', files)
    _git(other, 'push', 'origin', 'main')
    return _git(other, 'rev-parse', 'HEAD~1').strip(), _git(other, 'rev-parse', 'HEAD').strip()


def _check(monkeypatch, repo, bot_paths, pages):
    """Run main with a gh double answering activity pages [(entries, next cursor)] in turn."""
    # The variable both actions hand the input through, so a rename on any side fails here.
    for action in ('action.yml', 'publish/action.yml'):
        env = yaml.load((ROOT / action).read_text(encoding='utf-8'),
                        Loader=yaml.BaseLoader)['runs']['steps'][0]['env']
        assert env['FRESHNESS_BOT_PATHS'] == '${{ inputs.bot-paths }}', action
    monkeypatch.setenv('FRESHNESS_BOT_PATHS', bot_paths)
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    calls = []

    def gh(args, *_):
        calls.append(args[2])
        assert args[3:] == ['-H', 'Cache-Control: no-cache'], args
        if pages is None:
            return subprocess.CompletedProcess(args, 1, b'', b'gh: Not Found (HTTP 404)')
        entries, following = pages[int(args[2].partition('&after=')[2] or 0)]
        link = (f'Link: <https://api.github.com/repositories/1/activity?after={following}>; '
                'rel="next"\r\n' if following else '')
        out = f'HTTP/2.0 200 OK\nContent-Type: application/json\r\n{link}\r\n'
        return subprocess.CompletedProcess(args, 0, (out + json.dumps(entries)).encode(), b'')
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        code = _load().main(['gate_base_freshness.py', '--root', str(repo)], gh)
    return code, buffer.getvalue(), calls


def test_a_lone_bot_push_touching_only_its_paths_leaves_the_head_fresh(tmp, monkeypatch):
    repo, origin = _fixture(tmp)
    parent, sha = _push_as(tmp, origin, BOT, {'run_tests.py': 'x\n'})
    found = [{'activity_type': 'push', 'before': parent, 'after': sha}]
    code, out, calls = _check(monkeypatch, repo, f'{BOT} run_tests.py\n{BOT} README.md\n',
                              [([], '1'), (found, '2')])
    assert code == 0 and f'Exempt by bot-paths: {sha} chore(data): refresh' in out, out
    assert 'carries every commit on main' in out
    assert calls == [ACTIVITY, ACTIVITY + '&after=1']


# A pr_merge, a push moving main past more than the commit, another author (or the bot only as
# committer), an unlisted gate path, no entries, a merge, the newest PAGES pages lacking the
# push, or an unreadable activity: stale.
@pytest.mark.parametrize('email, files, activity, before, bot_paths, reads', [
    (BOT, {'run_tests.py': 'x\n'}, 'pr_merge', None, f'{BOT} run_tests.py', 1),
    (BOT, {'run_tests.py': 'x\n'}, 'push', '0' * 40, f'{BOT} run_tests.py', 1),
    ('fixture@example.com', {'run_tests.py': 'x\n'}, 'push', None, f'{BOT} run_tests.py', 0),
    ('committer', {'run_tests.py': 'x\n'}, 'push', None, f'{BOT} run_tests.py', 0),
    (BOT, {'run_tests.py': 'x\n'}, 'merge', None, f'{BOT} run_tests.py', 0),
    (BOT, {'run_tests.py': 'x\n', '.github/workflows/actionlint.yml': MOVED_GATE}, 'push', None,
     f'{BOT} run_tests.py', 0),
    (BOT, {'run_tests.py': 'x\n'}, 'push', None, '', 0),
    (BOT, {'run_tests.py': 'x\n'}, 'paged', None, f'{BOT} run_tests.py', 10),
    (BOT, {'run_tests.py': 'x\n'}, 'unreadable', None, f'{BOT} run_tests.py', 1),
])
def test_any_other_commit_still_stales_the_head(tmp, monkeypatch, email, files, activity, before,
                                                bot_paths, reads):
    repo, origin = _fixture(tmp)
    parent, sha = _push_as(tmp, origin, email, files, merge=activity == 'merge')
    kind = 'push' if activity == 'merge' else activity
    pages = [([{'activity_type': kind, 'before': before or parent, 'after': sha}], None)]
    if activity == 'paged':
        pages = [([], str(n + 1)) for n in range(sys.modules[_load().Bots.__module__].PAGES + 1)]
    code, out, calls = _check(monkeypatch, repo, bot_paths,
                              None if activity == 'unreadable' else pages)
    assert code == 1 and 'Exempt' not in out and 'Rebase onto main' in out, out
    assert len(calls) == reads
    assert (f'bot-paths: cannot read the push activity: gh: Not Found (HTTP 404); {sha[:12]} '
            'counts as stale' in out) == (activity == 'unreadable'), out


# A ratchet's record commit needs no entry; one that also changes an unlisted file, gate path or
# not, or that another author made or a pull request brought, stales.
@pytest.mark.parametrize('email, more, activity, bot_paths, code', [
    (BOT, [], 'push', '', 0), (BOT, ['data.json'], 'push', f'{BOT} data.json', 0),
    (BOT, ['data.json'], 'push', '', 1), ('fixture@example.com', [], 'push', '', 1),
    (BOT, [], 'pr_merge', '', 1)])
def test_a_record_commit_needs_no_entry(tmp, monkeypatch, email, more, activity, bot_paths, code):
    repo, origin = _fixture(tmp)
    _commit(repo, 'ci: read the records', {'.github/workflows/tests.yml':
                                           f'{TESTS_YML}      - run: cat {" ".join(RECORDS)}\n'})
    _git(repo, 'push', 'origin', 'main')
    parent, sha = _push_as(tmp, origin, email, dict.fromkeys(RECORDS + more, '{}\n'))
    found = [{'activity_type': activity, 'before': parent, 'after': sha}]
    got, out, _ = _check(monkeypatch, repo, bot_paths, [(found, None)])
    assert got == code and (code == 0 or '    pyright-baseline.json\n' in out), out


def test_a_rename_onto_a_listed_path_still_stales_the_head(tmp, monkeypatch):
    repo, origin = _fixture(tmp)
    _commit(repo, 'ci: a folder', {'ci/gate.cfg': 'one\ntwo\n', '.github/workflows/tests.yml':
                                   TESTS_YML + '      - run: ls ci/\n'})
    _git(repo, 'push', 'origin', 'main')
    other = Path(tmp) / 'rename'
    _git(tmp, 'clone', str(origin), str(other))
    _config(other)
    _git(other, 'mv', 'ci/gate.cfg', 'ci/data.cfg')
    _git(other, 'commit', '-m', 'chore(data): refresh', f'--author=bot <{BOT}>')
    _git(other, 'push', 'origin', 'main')
    parent, sha = _git(other, 'rev-parse', 'HEAD~1', 'HEAD').split()
    code, out, _ = _check(monkeypatch, repo, f'{BOT} ci/data.cfg', [
        ([{'activity_type': 'push', 'before': parent, 'after': sha}], None)])
    assert code == 1 and '    ci/gate.cfg\n' in out, out


def test_a_malformed_entry_refuses(tmp, monkeypatch):
    repo, _ = _fixture(tmp)
    code, out, _ = _check(monkeypatch, repo, 'run_tests.py', None)
    assert code == 1 and "bot-paths entry 'run_tests.py' is not `<author email> <path>`" in out
