"""publish: event routing, head objects, verdicts and revalidation (rules 2, 3, 4, 5, 6).

Every git behaviour runs against real repositories behind a bare origin; a
fork is a second bare repository the checkout reaches through
`url.<path>.insteadOf https://github.com/`, so the URL the stage builds is
the URL git is handed.
"""
import json
import subprocess

import pytest

import _publish as P
import _util
from _publish import FAIL, MISSING, Gh, Seq, World, git, run

POST = ('POST', f'repos/{P.REPO}/check-runs')
# A port nothing listens on: git's fetch over it is refused at once, a transient fault.
REFUSED = 'http://127.0.0.1:1/'


def _event(sha, answers=None, number=5, repo=P.REPO, ref='feat'):
    """Event-mode answers for a head nobody has published on yet."""
    return Gh({P.pull(number): P.head_of(sha), P.checks(sha): [{'check_runs': []}], POST: {},
               **(answers or {})}), P.pr_event(number, sha, ref, repo)


def _posted(world, monkeypatch, capsys, sha, **kwargs):
    gh, payload = _event(sha, **kwargs)
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target', payload=payload)
    assert [(method, endpoint) for method, endpoint, _ in gh.writes()] == [POST], result
    return result, gh.writes()[0][2]


def _missing(repo, sha):
    return subprocess.run(['git', '-C', str(repo), 'cat-file', '-e', f'{sha}^{{commit}}'],
                          capture_output=True, check=False).returncode != 0


def _snapshot(world):
    return git(world.author, 'rev-parse', 'origin/main')


def test_a_push_to_the_default_branch_reads_every_open_head(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    gh = Gh({P.pulls(): [[]]})
    result = run(world, monkeypatch, capsys, gh)
    assert result.code == 0 and [call.endpoint for call in gh.calls] == [P.pulls()[1]]


@pytest.mark.parametrize('event, payload, ref', [
    ('push', P.push_event('refs/heads/feature'), 'refs/heads/feature'),
    ('push', P.push_event('refs/heads/main2'), 'refs/heads/main2'),
    ('push', P.push_event('main'), 'main'),
    ('pull_request_target', P.pr_event(5, 'a' * 40, 'feat', base='release'), 'release'),
    ('pull_request', P.pr_event(5, 'a' * 40, 'feat'), 'refs/pull/1/merge'),
])
def test_any_other_branch_or_event_fails_without_a_call(tmp, monkeypatch, capsys,
                                                        event, payload, ref):
    world = World(tmp)
    world.clone_checkout()
    result = run(world, monkeypatch, capsys, Gh({}), event=event, payload=payload)
    assert result.code == 1 and result.summary is None
    assert result.err == [f'gate freshness runs only for the default branch main; '
                          f'this run is {event} on {ref}']


GOOD = 'a' * 40


@pytest.mark.parametrize('field, value, message', [
    ('sha', 'a' * 39, f"head sha {'a' * 39!r} is not 40 lowercase hex"),
    ('sha', 'a' * 41, f"head sha {'a' * 41!r} is not 40 lowercase hex"),
    ('sha', 'A' * 40, f"head sha {'A' * 40!r} is not 40 lowercase hex"),
    ('number', 0, 'pull request number 0 is not a positive integer'),
    ('number', -1, 'pull request number -1 is not a positive integer'),
    ('number', '5', "pull request number '5' is not a positive integer"),
    ('number', True, 'pull request number True is not a positive integer'),
    ('repo', 'owner/', "head repository 'owner/' is not owner/name"),
    ('repo', 'owner/name/extra', "head repository 'owner/name/extra' is not owner/name"),
    ('repo', 'name', "head repository 'name' is not owner/name"),
    ('repo', 'owner/..', "head repository 'owner/..' is not owner/name"),
    ('ref', '', "head ref '' is not a branch name"),
])
def test_a_malformed_event_head_is_a_global_failure(tmp, monkeypatch, capsys,
                                                    field, value, message):
    world = World(tmp)
    world.clone_checkout()
    payload = P.pr_event(5, GOOD, 'feat')
    pull = payload['pull_request']
    target = pull if field == 'number' else pull['head']
    target[field] = {'full_name': value} if field == 'repo' else value
    result = run(world, monkeypatch, capsys, Gh({}), event='pull_request_target',
                 payload=payload)
    assert result.code == 1 and result.err == [f'gate freshness: {message}']


@pytest.mark.parametrize('payload, cause', [
    ('{"missing": true}', 'FileNotFoundError'), ('{', 'JSONDecodeError'), ('[]', 'TypeError'),
    ('{"ref": "refs/heads/main"}', "KeyError('repository')"),
])
def test_an_unreadable_event_file_is_a_global_failure(tmp, monkeypatch, capsys, payload, cause):
    world = World(tmp)
    world.clone_checkout()
    missing = {'GITHUB_EVENT_PATH': str(world.tmp / 'none.json')} if 'missing' in payload else {}
    result = run(world, monkeypatch, capsys, Gh({}), payload=payload, environ=missing)
    assert result.code == 1 and len(result.err) == 1
    assert result.err[0].startswith(f'gate freshness: cannot read the event file: {cause}')


@pytest.mark.parametrize('default', ['', 7, None])
def test_an_event_without_a_default_branch_name_fails(tmp, monkeypatch, capsys, default):
    world = World(tmp)
    world.clone_checkout()
    payload = {'ref': 'refs/heads/main', 'repository': {'default_branch': default}}
    result = run(world, monkeypatch, capsys, Gh({}), payload=payload)
    assert result.code == 1
    assert result.err == [f'gate freshness: the event names no default branch: {default!r}']


def test_a_malformed_listed_head_is_dropped_and_its_sibling_runs(tmp, monkeypatch, capsys):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    world.clone_checkout()
    gh = Gh({P.pulls(): [[P.pull_obj(3, 'A' * 40, 'bad'), {'number': 6},
                          P.pull_obj(4, sha, 'feat')]],
             P.pull(4): P.head_of(sha)})
    result = run(world, monkeypatch, capsys, gh)
    assert result.code == 0 and gh.writes() == []
    assert f"dropping open pull request 3: head sha {'A' * 40!r} is not 40 lowercase hex" \
        in result.out
    assert "dropping open pull request 6: the pull request lacks KeyError('head')" in result.out
    assert result.out[-1].endswith('; evaluated 1/3 heads; 3 gate-paths entries')


def test_an_unreadable_snapshot_fetch_publishes_nothing(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    git(world.checkout, 'remote', 'set-url', 'origin', str(world.tmp / 'missing.git'))
    result = run(world, monkeypatch, capsys, Gh({}))
    assert result.code == 1 and result.err[0].startswith('gate freshness: cannot fetch origin/main')
    assert result.pauses == []


def test_a_snapshot_fetch_refused_once_is_retried(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    git(world.checkout, 'remote', 'set-url', 'origin', REFUSED + 'origin.git')
    result = run(world, monkeypatch, capsys, Gh({P.pulls(): [[]]}), on_pause=lambda: git(
        world.checkout, 'remote', 'set-url', 'origin', world.origin.as_uri()))
    assert (result.code, result.pauses) == (0, [2]), result
    assert result.err[0].startswith('fetch origin/main failed, retrying in 2s: ')


def test_an_unreadable_or_malformed_pull_list_publishes_nothing(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    for answer, cause, calls in ((FAIL, 'HTTP 502: Bad Gateway', 4),
                                 (MISSING, 'gh: Not Found (HTTP 404)', 1),
                                 ([{'number': 1}], 'is not a list of objects', 1)):
        gh = Gh({P.pulls(): answer})
        result = run(world, monkeypatch, capsys, gh)
        assert result.code == 1 and len(gh.calls) == calls and result.summary is None
        assert result.err[-1].startswith('gate freshness: ') and result.err[-1].endswith(cause)


def test_a_pull_list_read_failing_transiently_is_retried(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    gh = Gh({P.pulls(): Seq([FAIL, FAIL, [[]]])})
    result = run(world, monkeypatch, capsys, gh)
    assert (result.code, len(gh.calls), result.pauses) == (0, 3, [2, 4])


def test_a_same_repository_head_is_fetched_from_origin(tmp, monkeypatch, capsys):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    world.clone_checkout()
    assert _missing(world.checkout, sha)
    result, body = _posted(world, monkeypatch, capsys, sha)
    assert result.code == 0 and body['conclusion'] == 'success'
    assert not _missing(world.checkout, sha)


def test_a_fork_head_is_fetched_from_its_github_url(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.fork()
    sha = world.commit('topic', 'fork work', {'src.py': '1\n'}, remote='fork')
    world.clone_checkout()
    assert _missing(world.origin, sha)
    result, body = _posted(world, monkeypatch, capsys, sha, repo=P.FORK, ref='topic')
    assert result.code == 0 and body['output']['title'] == f'Fresh against main {world.base[:12]}'
    assert not _missing(world.checkout, sha)


def test_a_fork_head_fetch_refused_once_is_retried(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.fork()
    sha = world.commit('topic', 'fork work', {'src.py': '1\n'}, remote='fork')
    checkout = world.clone_checkout()
    forks = f'url.{(world.tmp / "forks").as_uri()}/.insteadOf'
    git(checkout, 'config', '--unset', forks)
    git(checkout, 'config', f'url.{REFUSED}.insteadOf', 'https://github.com/')

    def cure():
        git(checkout, 'config', '--unset', f'url.{REFUSED}.insteadOf')
        git(checkout, 'config', forks, 'https://github.com/')
    gh, payload = _event(sha, repo=P.FORK, ref='topic')
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target', payload=payload,
                 on_pause=cure)
    assert (result.code, result.pauses) == (0, [2]), result
    assert gh.writes()[0][2]['conclusion'] == 'success' and not _missing(checkout, sha)


def test_a_failed_head_fetch_compares_unreadable(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    result, body = _posted(world, monkeypatch, capsys, GOOD, repo=P.FORK)
    assert result.code == 1 and result.pauses == []
    assert 'fetching https://github.com/someone/fork heads failed; they will compare ' \
           'unreadable' in result.out
    assert body['conclusion'] == 'failure'
    assert body['output']['title'] == 'gate freshness could not be computed'
    lines = body['output']['summary'].split('\n')
    assert lines[0].startswith(f'`git log {world.base[:12]} ^{GOOD[:12]}` failed: ')
    assert lines[1:] == ['A compare that cannot be read is not evidence of freshness.',
                         f'main {world.base}']


def test_a_fresh_head_names_the_snapshot(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.commit('main', 'main moves a non-gate file', {'README.md': 'moved\n'})
    sha = world.commit('feat', 'feat', {'src.py': '1\n'}, start=world.base)
    world.clone_checkout()
    _, body = _posted(world, monkeypatch, capsys, sha)
    snapshot = _snapshot(world)
    output = body['output']
    assert body['conclusion'] == 'success'
    assert output['title'] == f'Fresh against main {snapshot[:12]}'
    assert output['summary'] == ('No commit on main that this head lacks touches a gate path.\n'
                                 f'main {snapshot}')


def test_a_stale_head_lists_every_stale_commit_and_its_gate_paths(tmp, monkeypatch, capsys):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    first = world.commit('main', 'ci', {'scripts/ci/a.py': '1\n'})
    world.commit('main', 'docs', {'README.md': 'docs\n', 'scripts/cix.py': '1\n'})
    last = world.commit('main', 'gates', {'setup.cfg': '[y]\n', '.github/workflows/x.yml': ''})
    gone = world.commit('main', 'drop', {}, deletes=['scripts/ci/gate.py'])
    world.clone_checkout()
    result, body = _posted(world, monkeypatch, capsys, sha)
    snapshot = _snapshot(world)
    assert result.code == 1 and body['conclusion'] == 'failure'
    assert body['output']['title'] == (f'Stale against main {snapshot[:12]}: {gone[:12]} '
                                       'touches scripts/ci/gate.py')
    assert body['output']['summary'].split('\n') == [
        f'{gone[:12]} touches scripts/ci/gate.py',
        f'{last[:12]} touches .github/workflows/x.yml, setup.cfg',
        f'{first[:12]} touches scripts/ci/a.py',
        'Rebase onto main so the head contains every gate-defining commit.',
        f'main {snapshot}']


BOT = '41898282+github-actions[bot]@users.noreply.github.com'
ACTIVITY = ('GET', f'repos/{P.REPO}/activity?ref=refs%2Fheads%2Fmain&activity_type=push'
            '&per_page=100')


# A head lacking only a bot's lone push to a listed gate path is fresh; the same commit
# merged through a pull request (a pr_merge activity), or an unreadable activity, stales it.
# A ratchet's record needs no bot-paths.
@pytest.mark.parametrize('path, activity, conclusion', [
    ('setup.cfg', 'push', 'success'), ('setup.cfg', 'pr_merge', 'failure'),
    ('setup.cfg', 'missing', 'failure'), ('.github/size-baseline.json', 'push', 'success')])
def test_a_lone_bot_push_to_its_paths_is_judged_as_the_root_action_judges_it(
        tmp, monkeypatch, capsys, path, activity, conclusion):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    git(world.author, 'config', 'user.email', BOT)
    pushed = world.commit('main', 'chore(data): refresh', {path: '[y]\n'})
    world.clone_checkout()
    entries = [{'activity_type': activity, 'before': world.base, 'after': pushed}]
    gh, payload = _event(sha, {ACTIVITY: MISSING if activity == 'missing' else
                               b'HTTP/2.0 200 OK\r\n\r\n' + json.dumps(entries).encode()})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target', payload=payload,
                 bot_paths=f'{BOT} setup.cfg', gate_paths=path)
    assert gh.writes()[0][2]['conclusion'] == conclusion, result
    assert ACTIVITY[1] in [call.endpoint for call in gh.calls]


def test_a_gated_file_renamed_out_of_its_family_counts_by_its_old_path(
        tmp, monkeypatch, capsys):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    moved = world.commit('main', 'move the gate out', {'tools/gate.py': 'pass\n'},
                         deletes=['scripts/ci/gate.py'])
    world.clone_checkout()
    result, body = _posted(world, monkeypatch, capsys, sha)
    assert result.code == 1 and body['conclusion'] == 'failure'
    assert body['output']['title'] == (f'Stale against main {moved[:12]}: {moved[:12]} '
                                       'touches scripts/ci/gate.py')
    assert body['output']['summary'].split('\n')[0] == f'{moved[:12]} touches scripts/ci/gate.py'


@pytest.mark.parametrize('evil', [False, True])
def test_a_merge_commit_the_head_lacks_counts_by_its_diff_against_each_parent(
        tmp, monkeypatch, capsys, evil):
    world = World(tmp)
    world.commit('side', 'side gate', {'scripts/ci/m.py': '1\n'})
    sha = world.commit('feat', 'feat on side', {'src.py': '1\n'}, start='side')
    world.commit('main', 'main moves', {'README.md': '2\n'})
    git(world.author, 'merge', '--quiet', '--no-ff', '-m', 'merge side', 'side')
    if evil:  # the merge's m.py differs from both parents, so -m lists it twice
        (world.author / 'scripts/ci/m.py').write_text('2\n', encoding='utf-8')
        git(world.author, 'commit', '--quiet', '--amend', '--no-edit', '--', 'scripts/ci/m.py')
    git(world.author, 'push', '--quiet', 'origin', 'main')
    merge = git(world.author, 'rev-parse', 'HEAD')
    world.clone_checkout()
    _, body = _posted(world, monkeypatch, capsys, sha)
    assert body['output']['title'] == (f'Stale against main {merge[:12]}: {merge[:12]} '
                                       'touches scripts/ci/m.py')
    assert body['output']['summary'].split('\n') == [
        f'{merge[:12]} touches scripts/ci/m.py',
        'Rebase onto main so the head contains every gate-defining commit.', f'main {merge}']


@pytest.mark.parametrize('reads, evaluated', [(1, 0), (2, 1)])  # before, after the verdict
def test_a_moved_head_is_skipped(tmp, monkeypatch, capsys, reads, evaluated):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    world.clone_checkout()
    gh, payload = _event(sha, {P.pull(5): Seq([P.head_of(sha)] * (reads - 1) + [P.head_of(GOOD)])})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target', payload=payload)
    assert result.code == 0 and gh.writes() == []
    assert 'head of pull request 5 moved; skipping' in result.out
    assert result.out[-1].endswith(f'evaluated {evaluated}/1 heads; 3 gate-paths entries')


def test_an_unreadable_revalidation_is_the_event_heads_error(tmp, monkeypatch, capsys):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    world.clone_checkout()
    for answer, cause in ((FAIL, 'cannot read pulls/5: HTTP 502: Bad Gateway'),
                          ({'head': {}}, "pulls/5 has no head sha: KeyError('sha')")):
        gh, payload = _event(sha, {P.pull(5): answer})
        result = run(world, monkeypatch, capsys, gh, event='pull_request_target',
                     payload=payload)
        assert result.code == 1 and gh.writes() == []
        assert f'pull request 5: {cause}' in result.out


# GitHub's documented output.summary limit (docs.github.com/en/rest/checks/runs), held here.
LIMIT = 65535
TAIL = '\nRebase onto main so the head contains every gate-defining commit.\nmain ' + 'c' * 40


def test_the_summary_limit_is_github_s_documented_one():
    assert _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git').SUMMARY_LIMIT == LIMIT


@pytest.mark.parametrize('total, first', [(600, 73), (490, 74)])
def test_a_shortened_summary_lists_every_commit_that_fits(total, first):
    """(600, 73) lands where the newline before a line decides its fit; (490, 74) where the
    omitted count drops from two digits to one."""
    publish_git = _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')
    hits, snapshot = _summary_of([first] + [100] * (total - 1))
    hits[f'{0:040x}'] = [f'scripts/ci/{"y" * first}.py']
    lines = [f'{sha[:12]} touches {paths[0]}' for sha, paths in hits.items()]

    def render(count):
        count_line = f'{total - count} more stale commit(s) not listed'
        return '\n'.join(lines[:count] + [count_line]) + TAIL
    short = publish_git.stale_summary(hits, 'main', snapshot)
    listed = short.count(' touches ')
    assert short == render(listed) and len(short) <= LIMIT < len(render(listed + 1))


def _summary_of(lines, snapshot='c' * 40):
    """Synthetic stale commits, each touching one path, built to the sizes the limit needs."""
    hits = {f'{n:040x}': [f'scripts/ci/{"x" * width}.py'] for n, width in enumerate(lines)}
    return hits, snapshot


def test_a_summary_at_the_limit_is_written_whole():
    publish_git = _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')
    hits, snapshot = _summary_of([100] * 400)
    hits[f'{400:040x}'] = ['scripts/ci/.py']
    width = LIMIT - len(publish_git.stale_summary(hits, 'main', snapshot))
    hits[f'{400:040x}'] = [f'scripts/ci/{"y" * width}.py']
    whole = publish_git.stale_summary(hits, 'main', snapshot)
    assert len(whole) == LIMIT and whole.count(' touches ') == 401
    assert whole.endswith(f'every gate-defining commit.\nmain {snapshot}')
    hits[f'{400:040x}'] = [f'scripts/ci/{"y" * (width + 1)}.py']
    short = publish_git.stale_summary(hits, 'main', snapshot)
    lines = short.split('\n')
    assert len(short) <= LIMIT and short.count(' touches ') == 400
    assert lines[-3:] == ['1 more stale commit(s) not listed',
                          'Rebase onto main so the head contains every gate-defining commit.',
                          f'main {snapshot}']


def test_a_shortened_summary_lists_what_fits_and_counts_the_rest():
    publish_git = _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')
    hits, snapshot = _summary_of([300] * 1000)
    short = publish_git.stale_summary(hits, 'main', snapshot)
    listed = short.count(' touches ')
    assert 0 < listed < 1000 and len(short) <= LIMIT
    assert short.split('\n')[listed] == f'{1000 - listed} more stale commit(s) not listed'
    assert len(short) + len(short.split('\n')[listed - 1]) + 1 > LIMIT
    assert P.load().stamp_of({'output': {'summary': short}}, 'main') == snapshot


def test_a_shortened_summary_fills_the_limit_exactly_and_no_further():
    publish_git = _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')
    snapshot, tail = 'c' * 40, ('\nRebase onto main so the head contains every gate-defining '
                                'commit.\nmain ' + 'c' * 40)

    def lines(width):
        return [f'{n:040x}'[:12] + f' touches scripts/ci/{"x" * (width if n == 399 else 100)}.py'
                for n in range(400)]
    count = '10 more stale commit(s) not listed'  # longer than each unlisted `... touches x`
    width = LIMIT - len('\n'.join(lines(0) + [count]) + tail)
    hits = {f'{n:040x}': [line.split(' touches ')[1]] for n, line in enumerate(lines(width))}
    hits.update({f'{n:040x}': ['x'] for n in range(400, 410)})
    assert publish_git.stale_summary(hits, 'main', snapshot) == '\n'.join(
        lines(width) + [count]) + tail


def test_a_shortened_summary_lists_the_newest_commits_without_a_gap():
    publish_git = _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')
    widths = [0] * 600
    widths[300] = LIMIT  # one commit's line alone passes the limit; the 299 after it fit
    hits, snapshot = _summary_of(widths)
    short = publish_git.stale_summary(hits, 'main', snapshot)
    assert short.count(' touches ') == 300
    assert short.split('\n')[300] == '300 more stale commit(s) not listed'
