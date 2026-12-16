"""publish on pull_request_target: carrier selection, POST, PATCH, rename and
the event head's retry (rules 7 and 9). Each test pins the exact write set."""
import pytest

import _publish as P
import _util
from _publish import EXTERNAL, FAIL, Gh, Seq, World, check, git, run

POST = ('POST', f'repos/{P.REPO}/check-runs')
RETIRE = {'name': 'superseded gate freshness'}


def patch(ident):
    return 'PATCH', f'repos/{P.REPO}/check-runs/{ident}'


def _world(tmp, stale=False):
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    if stale:
        world.commit('main', 'gate moves', {'setup.cfg': '[moved]\n'})
    world.clone_checkout()
    return world, sha, git(world.author, 'rev-parse', 'origin/main')


def _publish(world, monkeypatch, capsys, sha, listed, answers=None):
    gh = Gh({P.pull(5): P.head_of(sha), P.checks(sha): [{'check_runs': listed}],
             **(answers or {})})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target',
                 payload=P.pr_event(5, sha, 'feat'))
    return result, gh


def _body(snapshot, stale_title=None, summary=None):
    title = stale_title or f'Fresh against main {snapshot[:12]}'
    return {'name': 'gate freshness', 'status': 'completed',
            'conclusion': 'failure' if stale_title else 'success',
            'details_url': P.DETAILS, 'external_id': EXTERNAL,
            'output': {'title': title, 'summary': summary or (
                'No commit on main that this head lacks touches a gate path.\n'
                f'main {snapshot}')}}


def test_no_check_of_the_name_posts_one_completed_check(tmp, monkeypatch, capsys):
    world, sha, snapshot = _world(tmp)
    others = [check(1, slug='dependabot'), {**check(2), 'app': None},
              {**check(3), 'name': 'superseded gate freshness'}]
    result, gh = _publish(world, monkeypatch, capsys, sha, others, {POST: {}})
    assert gh.writes() == [(*POST, {**_body(snapshot), 'head_sha': sha})]
    assert result.code == 0
    assert result.out[0] == f'#5 {sha[:12]} success written: Fresh against main {snapshot[:12]}'


def test_beside_only_the_job_check_it_reports_needs_run(tmp, monkeypatch, capsys):
    for stale, code in ((False, 0), (True, 1)):
        world, sha, _ = _world(tmp / str(stale), stale)
        job = check(900, conclusion=None, status='in_progress', external_id='a-uuid')
        owned_running = check(901, conclusion=None, status='in_progress')
        result, gh = _publish(world, monkeypatch, capsys, sha, [job, owned_running])
        assert gh.writes() == [] and result.code == code
        assert result.out[0].split(':')[0].endswith(' needs-run')


def test_the_newest_owned_check_is_patched_and_the_rest_renamed(tmp, monkeypatch, capsys):
    world, sha, snapshot = _world(tmp)
    listed = [check(10), check(20), check(15, external_id='other'),
              check(30, conclusion=None, status='in_progress'), check(12)]
    result, gh = _publish(world, monkeypatch, capsys, sha, listed,
                          {patch(20): {}, patch(10): {}, patch(12): {}})
    assert gh.writes() == [(*patch(20), _body(snapshot)), (*patch(10), RETIRE),
                           (*patch(12), RETIRE)]
    assert result.code == 0 and result.out[-1].startswith('gate freshness: written 1,')


@pytest.mark.parametrize('stamped', ['base', 'snapshot'])
def test_a_carrier_stamped_with_this_snapshot_or_older_is_patched(tmp, monkeypatch, capsys,
                                                                  stamped):
    world, sha, snapshot = _world(tmp, stale=True)
    stamp = world.base if stamped == 'base' else snapshot
    listed = [check(20, summary=f'Fresh against main\nmain {stamp}\n')]
    result, gh = _publish(world, monkeypatch, capsys, sha, listed, {patch(20): {}})
    assert [write[:2] for write in gh.writes()] == [patch(20)]
    assert gh.writes()[0][2]['conclusion'] == 'failure' and result.code == 1


def test_a_carrier_stamped_newer_is_kept(tmp, monkeypatch, capsys):
    world, sha, snapshot = _world(tmp, stale=True)
    git(world.checkout, 'commit', '--quiet', '--allow-empty', '-m', 'newer than the snapshot')
    newer = git(world.checkout, 'rev-parse', 'HEAD')
    assert newer != snapshot
    listed = [check(10), check(20, summary=f'Fresh\nmain {newer}')]
    result, gh = _publish(world, monkeypatch, capsys, sha, listed, {patch(10): {}})
    assert gh.writes() == [(*patch(10), RETIRE)]
    assert result.out[0].startswith(f'#5 {sha[:12]} failure kept: ') and result.code == 1


def test_an_unstamped_red_is_never_replaced_by_a_green(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    for summary in (None, 'no stamp', f'master {"c" * 40}', f'main {"c" * 39}'):
        listed = [check(20, conclusion='failure', summary=summary)]
        result, gh = _publish(world, monkeypatch, capsys, sha, listed)
        assert gh.writes() == [] and result.code == 0
        assert result.out[0].split(':')[0].endswith('success kept')


def test_an_unstamped_carrier_of_either_colour_is_replaced_by_a_red(tmp, monkeypatch, capsys):
    world, sha, snapshot = _world(tmp, stale=True)
    for carrier in ('success', 'failure'):
        result, gh = _publish(world, monkeypatch, capsys, sha, [check(20, carrier)],
                              {patch(20): {}})
        assert [write[:2] for write in gh.writes()] == [patch(20)] and result.code == 1
        assert gh.writes()[0][2]['output']['summary'].endswith(f'\nmain {snapshot}')


def test_an_ordering_git_cannot_decide_is_refused_without_a_write(tmp, monkeypatch, capsys):
    world, sha, snapshot = _world(tmp)
    listed = [check(10), check(20, summary=f'main {"b" * 40}')]
    result, gh = _publish(world, monkeypatch, capsys, sha, listed)
    assert gh.writes() == [] and result.code == 1
    assert result.out[0] == (f"pull request 5: cannot order the carrier's stamp {'b' * 40} "
                             f'against main {snapshot[:12]}; writing nothing')


@pytest.mark.parametrize('listing, cause', [
    ([{'check_runs': [{**check(20), 'id': '20'}]}], 'without an integer id and a status'),
    ([{'check_runs': [{**check(20), 'id': True}]}], 'without an integer id and a status'),
    ([{'check_runs': [{**check(20), 'status': None}]}], 'without an integer id and a status'),
    ([{'check_runs': [{'name': 'gate freshness'}]}], 'without an integer id and a status'),
    ([{'total_count': 0}], "lacks 'check_runs': KeyError('check_runs')"),
    ([{'check_runs': ['20']}], 'is not a list of objects'),
    ({'check_runs': []}, 'is not a list of objects'),
])
def test_a_malformed_listing_is_refused_before_any_write(tmp, monkeypatch, capsys,
                                                         listing, cause):
    world, sha, _ = _world(tmp)
    gh = Gh({P.pull(5): P.head_of(sha), P.checks(sha): listing})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target',
                 payload=P.pr_event(5, sha, 'feat'))
    assert gh.writes() == [] and result.code == 1
    assert result.out[0].startswith('pull request 5: ') and result.out[0].endswith(cause)


def test_a_rename_failing_every_retry_still_counts_the_verdict_written(tmp, monkeypatch,
                                                                       capsys):
    world, sha, _ = _world(tmp)
    result, gh = _publish(world, monkeypatch, capsys, sha, [check(10), check(20)],
                          {patch(20): {}, patch(10): FAIL})
    assert [write[:2] for write in gh.writes()] == [patch(20)] + [patch(10)] * 4
    assert result.pauses == [2, 4, 8]
    assert result.out[-1].startswith('gate freshness: written 1, reran 0, kept 0;')
    assert result.code == 1
    assert result.err[-1] == 'gate freshness: writes failed: PATCH check-runs/10'


def test_a_write_succeeding_on_its_retry_passes(tmp, monkeypatch, capsys):
    world, sha, snapshot = _world(tmp)
    result, gh = _publish(world, monkeypatch, capsys, sha, [], {POST: Seq([FAIL, {}])})
    body = {**_body(snapshot), 'head_sha': sha}
    assert gh.writes() == [(*POST, body), (*POST, body)] and result.code == 0
    # The retry re-read the head's checks and found none of its own before posting again.
    assert [call.endpoint for call in gh.calls].count(P.checks(sha)[1]) == 2
    assert result.pauses == [2]
    assert 'POST check-runs failed, retrying in 2s: HTTP 502: Bad Gateway' in result.err


def test_a_post_whose_answer_was_lost_is_not_posted_again(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    landed = Seq([[{'check_runs': []}], [{'check_runs': [check(30)]}]])
    result, gh = _publish(world, monkeypatch, capsys, sha, [],
                          {POST: Seq([FAIL]), P.checks(sha): landed})
    assert [write[:2] for write in gh.writes()] == [POST] and result.code == 0
    assert result.out[-2].split(':')[0].endswith('success written')


def test_a_post_whose_re_read_lists_only_another_s_check_is_posted_again(tmp, monkeypatch,
                                                                         capsys):
    world, sha, _ = _world(tmp)
    others = Seq([[{'check_runs': []}], [{'check_runs': [check(30, external_id='a-uuid')]}]])
    result, gh = _publish(world, monkeypatch, capsys, sha, [],
                          {POST: Seq([FAIL, {}]), P.checks(sha): others})
    assert [write[:2] for write in gh.writes()] == [POST, POST] and result.code == 0


def test_a_post_whose_landing_cannot_be_read_is_not_posted_again(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    unread = Seq([[{'check_runs': []}], P.MISSING])
    result, gh = _publish(world, monkeypatch, capsys, sha, [],
                          {POST: Seq([FAIL]), P.checks(sha): unread})
    assert [write[:2] for write in gh.writes()] == [POST] and result.code == 1
    assert result.err[-1] == 'gate freshness: writes failed: POST check-runs'


def test_a_post_failing_every_retry_fails_the_step(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    result, gh = _publish(world, monkeypatch, capsys, sha, [], {POST: FAIL})
    assert len(gh.writes()) == 4 and result.code == 1 and result.pauses == [2, 4, 8]
    assert 'POST check-runs failed: HTTP 502: Bad Gateway' in result.out
    assert result.out[-2].split(':')[0].endswith('success write-failed')
    assert result.err[-1] == 'gate freshness: writes failed: POST check-runs'


def test_a_decisive_write_failure_is_not_retried(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    result, gh = _publish(world, monkeypatch, capsys, sha, [], {POST: P.MISSING})
    assert len(gh.writes()) == 1 and result.code == 1 and result.pauses == []
    assert 'POST check-runs failed: gh: Not Found (HTTP 404)' in result.out
    assert result.err == ['gate freshness: writes failed: POST check-runs']


def test_dry_run_counts_no_write(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    gh = Gh({P.pull(5): P.head_of(sha), P.checks(sha): [{'check_runs': []}]})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target',
                 payload=P.pr_event(5, sha, 'feat'), dry_run='true')
    assert gh.writes() == [] and result.code == 0 and 'dry run: would POST check-runs' in result.out
    assert result.out[-2].split(':')[0] == f'#5 {sha[:12]} success would-write'
    assert result.out[-1].startswith('gate freshness: written 0, reran 0, kept 0;')


def test_a_custom_external_id_owns_its_checks(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    gh = Gh({P.pull(5): P.head_of(sha), patch(20): {},
             P.checks(sha): [{'check_runs': [check(10), check(20, external_id='legacy/v1')]}]})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target',
                 payload=P.pr_event(5, sha, 'feat'), external_id='legacy/v1')
    assert [write[:2] for write in gh.writes()] == [patch(20)] and result.code == 0
    assert gh.writes()[0][2]['external_id'] == 'legacy/v1'


def test_a_head_moving_before_the_carrier_patch_is_not_written(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp)
    moves = Seq([P.head_of(sha), P.head_of('f' * 40)])
    result, gh = _publish(world, monkeypatch, capsys, sha, [check(10), check(20)],
                          {P.pull(5): moves})
    assert gh.writes() == [] and result.code == 0
    assert 'head of pull request 5 moved; skipping' in result.out


def test_a_shortened_summary_s_stamp_orders_on_the_next_run(tmp, monkeypatch, capsys):
    world, sha, _ = _world(tmp, stale=True)
    publish_git = _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')
    git(world.checkout, 'commit', '--quiet', '--allow-empty', '-m', 'newer than the snapshot')
    newer = git(world.checkout, 'rev-parse', 'HEAD')
    long = {f'{n:040x}': [f'scripts/ci/{"x" * 300}.py'] for n in range(1000)}
    for stamp, writes in ((newer, []), (world.base, [patch(20)])):
        summary = publish_git.stale_summary(long, 'main', stamp)
        assert 'more stale commit(s) not listed' in summary
        result, gh = _publish(world, monkeypatch, capsys, sha,
                              [check(20, 'failure', summary=summary)], {patch(20): {}})
        assert [write[:2] for write in gh.writes()] == writes and result.code == 1


@pytest.mark.parametrize('redefined', [False, True])
def test_a_run_under_an_older_definition_writes_red(tmp, monkeypatch, capsys, redefined):
    """main gates setup.cfg after the run's commit; the run's older gate-paths read fresh."""
    world = World(tmp)
    sha = world.commit('feat', 'feat', {'src.py': '1\n'})
    world.clone_checkout()
    redefinition = {P.WORKFLOW: P.WORKFLOW_TEXT + '# setup.cfg\n'} if redefined else {}
    snapshot = world.commit('main', 'move setup.cfg', {'setup.cfg': '[moved]\n', **redefinition})
    gh = Gh({P.pull(5): P.head_of(sha), P.checks(sha): [{'check_runs': []}], POST: {}})
    result = run(world, monkeypatch, capsys, gh, event='pull_request_target',
                 payload=P.pr_event(5, sha, 'feat'), gate_paths='scripts/ci/**\n')
    (_, _, body), = gh.writes()
    title = f'Gate definition changed: {P.WORKFLOW} differs from' if redefined else 'Fresh against'
    assert (body['conclusion'], body['output']['title'], result.code) == (
        ('failure', 'success')[not redefined], f'{title} main {snapshot[:12]}', int(redefined))
    assert body['output']['summary'].endswith(f'\nmain {snapshot}')
