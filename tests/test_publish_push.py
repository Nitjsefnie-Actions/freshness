"""publish on a default-branch push: keep, re-run and every loud skip, the
retry across heads, the no-cache reads and the report (rules 8, 9, 11, 12)."""
import json
import sys

import pytest

import _publish as P
from _publish import FAIL, Gh, Seq, World, check, run, run_obj

OTHER = 'f' * 40
WORKFLOW_BYTES = P.WORKFLOW_TEXT.encode()


def rerun(ident):
    return 'POST', f'repos/{P.REPO}/actions/runs/{ident}/rerun'


def _world(tmp, heads=1):
    """heads stale branches (b1, b2, ...) behind a gate commit, then the runner's checkout."""
    world = World(tmp)
    shas = [world.commit(f'b{n}', f'head {n}', {f'src{n}.py': '1\n'}, start=world.base)
            for n in range(1, heads + 1)]
    world.commit('main', 'gate moves', {'setup.cfg': '[moved]\n'})
    world.clone_checkout()
    return world, shas


def _stale(number, sha, run_id, answers=None):
    """Answers for one stale head whose newest check is green and whose copy is unedited."""
    return {P.pull(number): P.head_of(sha), P.checks(sha): [{'check_runs': [check(1)]}],
            P.content(sha): WORKFLOW_BYTES,
            P.runs(sha): [{'workflow_runs': [run_obj(run_id, sha, f'b{number}')]}],
            rerun(run_id): b'', **(answers or {})}


def _push(world, monkeypatch, capsys, shas, answers, **inputs):
    listed = [P.pull_obj(n, sha, f'b{n}') for n, sha in enumerate(shas, 1)]
    gh = Gh({P.pulls(): [listed], **answers})
    return run(world, monkeypatch, capsys, gh, **inputs), gh


def test_a_fresh_head_is_kept_without_a_check_read(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.commit('main', 'gate moves', {'setup.cfg': '[moved]\n'})
    sha = world.commit('b1', 'head', {'src.py': '1\n'})
    world.clone_checkout()
    result, gh = _push(world, monkeypatch, capsys, [sha], {P.pull(1): P.head_of(sha)})
    assert result.code == 0 and gh.writes() == []
    assert [call.endpoint for call in gh.calls] == [P.pulls()[1], P.pull(1)[1], P.pull(1)[1]]
    assert result.out[0].split(':')[0] == f'#1 {sha[:12]} success kept'


def test_a_head_whose_newest_check_is_red_is_kept(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    listed = [check(50, 'failure'), check(40), check(60, 'failure', slug='other-app')]
    result, gh = _push(world, monkeypatch, capsys, [sha],
                       {P.pull(1): P.head_of(sha), P.checks(sha): [{'check_runs': listed}]})
    assert result.code == 0 and gh.writes() == []
    assert result.out[0].split(':')[0] == f'#1 {sha[:12]} failure kept'


def test_a_stale_head_reruns_its_newest_matching_event_run(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    candidates = [run_obj(7, sha, 'b1'), run_obj(9, sha, 'b1'), run_obj(11, sha, 'other'),
                  run_obj(12, sha, 'b1', repo=P.FORK), run_obj(13, sha, 'b1', path='x.yml'),
                  run_obj(14, sha, 'b1', event='pull_request'), run_obj(15, OTHER, 'b1')]
    answers = _stale(1, sha, 9, {
        P.checks(sha): [{'check_runs': [check(40, 'failure'), check(50)]}],
        P.runs(sha): [{'workflow_runs': candidates[:3]}, {'workflow_runs': candidates[3:]}]})
    result, gh = _push(world, monkeypatch, capsys, [sha], answers)
    assert gh.writes() == [(*rerun(9), None)] and result.code == 0
    assert [call.endpoint for call in gh.calls].count(P.pull(1)[1]) == 3
    assert result.out[-2].split(':')[0] == f'#1 {sha[:12]} failure reran'


def test_an_edited_or_unreadable_definition_is_skipped_loudly(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    for answer, line in (
            (WORKFLOW_BYTES + b'# x\n', f'head carries an edited gate definition: {P.WORKFLOW}'),
            (FAIL, f'pull request 1: cannot read contents/{P.WORKFLOW}?ref={sha}: HTTP 502: '
                   'Bad Gateway')):
        result, gh = _push(world, monkeypatch, capsys, [sha],
                           _stale(1, sha, 9, {P.content(sha): answer}))
        assert result.code == 0 and gh.writes() == [] and line in result.out


def test_a_head_with_no_matching_event_run_is_skipped(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    for listed in ([], [run_obj(9, sha, 'other')]):
        result, gh = _push(world, monkeypatch, capsys, [sha], _stale(1, sha, 9, {
            P.runs(sha): [{'workflow_runs': listed}]}))
        assert result.code == 0 and gh.writes() == []
        assert f'no completed pull_request_target run of {P.WORKFLOW} for this head' \
            in result.out


def test_an_unreadable_head_is_rerun_rather_than_kept(tmp, monkeypatch, capsys):
    world, _ = _world(tmp)
    absent = 'a' * 40
    result, gh = _push(world, monkeypatch, capsys, [absent], _stale(1, absent, 9))
    assert gh.writes() == [(*rerun(9), None)] and result.code == 0
    assert result.out[-2] == f'#1 {absent[:12]} failure reran: gate freshness could not be computed'


def test_a_head_moving_at_the_run_listing_is_not_rerun(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    moves = Seq([P.head_of(sha), P.head_of(sha), P.head_of(OTHER)])
    result, gh = _push(world, monkeypatch, capsys, [sha], _stale(1, sha, 9, {P.pull(1): moves}))
    assert result.code == 0 and gh.writes() == []
    assert 'head of pull request 1 moved; skipping' in result.out


def test_a_malformed_runs_listing_skips_only_its_head(tmp, monkeypatch, capsys):
    world, (one, two) = _world(tmp, heads=2)
    for broken in ([{'total_count': 1}], [{'workflow_runs': [{'id': 9}]}],
                   [{'workflow_runs': [{**run_obj(9, one, 'b1'), 'id': '9'}]}]):
        answers = {**_stale(1, one, 9, {P.runs(one): broken}), **_stale(2, two, 8)}
        result, gh = _push(world, monkeypatch, capsys, [one, two], answers)
        assert gh.writes() == [(*rerun(8), None)] and result.code == 0
        assert result.out[0].startswith('pull request 1: ')


def test_an_unreadable_check_listing_skips_without_failing(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    result, gh = _push(world, monkeypatch, capsys, [sha], _stale(1, sha, 9, {
        P.checks(sha): FAIL}))
    assert result.code == 0 and gh.writes() == []
    assert result.out[1].split(':')[0] == f'#1 {sha[:12]} failure skipped'


def test_a_rerun_failing_twice_fails_the_run_after_its_siblings(tmp, monkeypatch, capsys):
    world, (one, two) = _world(tmp, heads=2)
    answers = {**_stale(1, one, 7, {rerun(7): Seq([FAIL, FAIL])}), **_stale(2, two, 8)}
    result, gh = _push(world, monkeypatch, capsys, [one, two], answers)
    assert gh.writes() == [(*rerun(7), None), (*rerun(7), None), (*rerun(8), None)]
    assert result.code == 1
    assert result.err == ['gate freshness: writes failed twice: POST actions/runs/7/rerun']


def test_a_rerun_succeeding_on_its_retry_passes(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    result, gh = _push(world, monkeypatch, capsys, [sha],
                       _stale(1, sha, 7, {rerun(7): Seq([FAIL, b''])}))
    assert gh.writes() == [(*rerun(7), None), (*rerun(7), None)] and result.code == 0
    assert result.out[-1].startswith('gate freshness: written 0, reran 1, kept 0;')
    title = result.out[-2].split(': ', 1)[1]
    assert result.summary == ('1 of 1 open pull-request head(s) on main hold a gate-defining '
                              f'commit they lack\n\n- #1 {sha[:12]}: {title}\n')


def test_every_read_is_uncached_and_every_list_paginated(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    _, gh = _push(world, monkeypatch, capsys, [sha], _stale(1, sha, 9))
    reads = [call for call in gh.calls if call.method == 'GET']
    assert len(reads) == 7 and len(gh.calls) == 8
    lists = ('/pulls?', '/check-runs?', '/actions/runs?')
    for call in reads:
        listing = any(part in call.endpoint for part in lists)
        assert call.flags == ({'--paginate', '--slurp'} if listing else set()), call
        raw = ('Accept: application/vnd.github.raw+json',) if '/contents/' in call.endpoint else ()
        assert call.headers == ('Cache-Control: no-cache',) + raw, call


def test_the_report_counts_and_summarises_every_head(tmp, monkeypatch, capsys):
    world, (one, two, three) = _world(tmp, heads=3)
    fresh = world.commit('b4', 'fresh head', {'src4.py': '1\n'}, start='main')
    answers = {**_stale(1, one, 9), P.pull(2): P.head_of(OTHER),
               P.pull(3): P.head_of(three),
               P.checks(three): [{'check_runs': [check(5, 'failure')]}],
               P.pull(4): P.head_of(fresh)}
    result, _ = _push(world, monkeypatch, capsys, [one, two, three, fresh], answers)
    snapshot = P.git(world.author, 'rev-parse', 'origin/main')
    stale = f'Stale against main {snapshot[:12]}: {snapshot[:12]} touches setup.cfg'
    assert result.out[-5:] == [
        f'#1 {one[:12]} failure reran: {stale}', f'#2 {two[:12]} none moved: no verdict',
        f'#3 {three[:12]} failure kept: {stale}',
        f'#4 {fresh[:12]} success kept: Fresh against main {snapshot[:12]}',
        'gate freshness: written 0, reran 1, kept 2; evaluated 3/4 heads; 3 gate-paths entries']
    assert result.summary == (
        '2 of 4 open pull-request head(s) on main hold a gate-defining commit they lack\n\n'
        f'- #1 {one[:12]}: {stale}\n- #3 {three[:12]}: {stale}\n'
        '1 head(s) were not evaluated; the log says why.\n')


def test_the_summary_counts_and_lists_stale_heads_and_names_unreadable_ones(
        tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    absent = 'a' * 40  # a fork head no fetch reaches, so only it compares unreadable
    listed = [P.pull_obj(1, sha, 'b1'), P.pull_obj(2, absent, 'b2', P.FORK)]
    gh = Gh({P.pulls(): [listed], **_stale(1, sha, 9), P.pull(2): P.head_of(absent),
             P.checks(absent): [{'check_runs': [check(3, 'failure')]}]})
    result = run(world, monkeypatch, capsys, gh)
    stale = result.out[-3].split(': ', 1)[1]
    assert stale.startswith('Stale against main ')
    assert result.summary == (
        '1 of 2 open pull-request head(s) on main hold a gate-defining commit they lack\n\n'
        f'- #1 {sha[:12]}: {stale}\n'
        f'- #2 {absent[:12]}: could not be compared; the log names why\n')


def test_a_run_of_fresh_heads_says_so(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    result, _ = _push(world, monkeypatch, capsys, [], {})
    assert result.summary == ('0 of 0 open pull-request head(s) on main hold a gate-defining '
                              'commit they lack\n\n'
                              'Every open pull-request head on main is fresh.\n')


def test_dry_run_writes_reruns_and_summarises_nothing(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    result, gh = _push(world, monkeypatch, capsys, [sha], _stale(1, sha, 9), dry_run='true')
    assert gh.writes() == [] and result.summary is None and result.code == 0
    assert 'dry run: would POST actions/runs/9/rerun' in result.out
    assert result.out[-2].split(':')[0] == f'#1 {sha[:12]} failure would-rerun'
    assert result.out[-1] == ('gate freshness: written 0, reran 0, kept 0; evaluated 1/1 heads; '
                              '3 gate-paths entries')


def test_the_gh_transport_hands_gh_its_arguments_and_body(tmp, monkeypatch):
    module = P.load()
    echo = tmp / 'gh.py'
    echo.write_text('import json, sys\nprint(json.dumps([sys.argv[1:], sys.stdin.read()]))\n',
                    encoding='utf-8')
    monkeypatch.setattr(sys.modules['publish_github'], 'GH', (sys.executable, str(echo)))
    done = module.run_gh(['api', '-X', 'POST', 'x'], b'{"a": 1}')
    assert done.returncode == 0
    assert json.loads(done.stdout) == [['api', '-X', 'POST', 'x'], '{"a": 1}']


def test_a_head_moving_after_its_verdict_is_not_read_further(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    moves = Seq([P.head_of(sha), P.head_of(OTHER)])
    result, gh = _push(world, monkeypatch, capsys, [sha], _stale(1, sha, 9, {P.pull(1): moves}))
    assert gh.writes() == [] and len(gh.calls) == 3 and result.code == 0
    assert result.out[-2].split(':')[0] == f'#1 {sha[:12]} failure moved'


def test_a_workflow_the_snapshot_lacks_is_skipped(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    other = '.github/workflows/other.yml'
    result, gh = _push(world, monkeypatch, capsys, [sha],
                       _stale(1, sha, 9, {P.content(sha, other): WORKFLOW_BYTES}),
                       environ={'GITHUB_WORKFLOW_REF': f'{P.REPO}/{other}@refs/heads/main'})
    assert gh.writes() == [] and result.code == 0
    assert result.out[0].startswith(f'pull request 1: cannot read {other} at ')


def test_a_gh_that_cannot_start_is_a_failed_write(tmp, monkeypatch, capsys):
    world, (sha,) = _world(tmp)
    result, gh = _push(world, monkeypatch, capsys, [sha],
                       _stale(1, sha, 7, {rerun(7): OSError('gh: not found')}))
    assert len(gh.writes()) == 2 and result.code == 1
    assert 'POST actions/runs/7/rerun failed on attempt 2: gh: not found' in result.out


@pytest.mark.parametrize('ref', [
    '', f'other/repo/{P.WORKFLOW}@refs/heads/main', f'{P.WORKFLOW}@refs/heads/main',
    f'{P.REPO}/{P.WORKFLOW}',
    f'{P.REPO}/scripts/x.yml@refs/heads/main', f'{P.REPO}/.github/workflows/../x.yml@r'])
def test_a_workflow_ref_naming_no_workflow_is_a_global_failure(tmp, monkeypatch, capsys, ref):
    world = World(tmp)
    world.clone_checkout()
    result, gh = _push(world, monkeypatch, capsys, [], {}, environ={'GITHUB_WORKFLOW_REF': ref})
    assert result.code == 1 and gh.calls == []
    assert result.err == [f'gate freshness: GITHUB_WORKFLOW_REF {ref!r} names no workflow of '
                          f'{P.REPO}']
