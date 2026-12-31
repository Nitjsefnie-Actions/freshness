"""publish inputs: the gate-paths grammar, every other input's refusal, the call
budget, the coverage check, publish/action.yml's step and the README install
block (rules 1, 3, 10, 11, 13, 14, 16)."""
import os
import re
import subprocess
import sys

import pytest
import yaml

import _publish as P
import _util
from _publish import FAIL, Gh, World, run

# The adoption workflow of the issue that specified this action, pins left as placeholders.
ADOPTION = '''\
name: gate freshness
on:  ZIZMOR
  push:
    branches: [main, master]
  pull_request_target:
    branches: [main, master]
    types: [opened, synchronize, reopened, edited, ready_for_review]
permissions:
  actions: write
  checks: write
  contents: read
  pull-requests: read
concurrency:
  group: gate-freshness-${{ github.event.pull_request.number || github.sha }}
  cancel-in-progress: true
jobs:
  publish-freshness:
    name: gate freshness
    runs-on: ubuntu-latest
    timeout-minutes: 35
    permissions:
      actions: write
      checks: write
      contents: read
      pull-requests: read
    steps:
      - uses: actions/checkout@<sha> # v<release>
        with:
          persist-credentials: false
      - uses: Nitjsefnie-Actions/freshness/publish@<sha> # v<release>
        with:
          github-token: ${{ github.token }}
          gate-paths: |
            <the consumer's entries, one per line>
'''.replace('ZIZMOR', '# zizmor: ignore[dangerous-triggers] the publish stage checks out the '
                      'default branch only and runs nothing from the pull request')


def _git_half():
    return _util.load(P.ROOT / 'scripts/ci/publish_git.py', 'publish_git')


def _quiet_run(tmp, monkeypatch, capsys, **inputs):
    """A push run over no open pull request: only the PR list may be read."""
    world = World(tmp)
    world.clone_checkout()
    gh = Gh({P.pulls(): [[]]})
    return run(world, monkeypatch, capsys, gh, **inputs), gh


def test_the_grammar_reads_dir_and_exact_entries():
    gate = _git_half().parse_gate_paths('  scripts/ci/**\n\n setup.cfg \n.gitleaks.toml\n')
    assert (gate.dirs, gate.exacts, gate.entries) == (
        ('scripts/ci',), ('setup.cfg', '.gitleaks.toml'), 3)
    matches = {path: gate.matches(path) for path in (
        'scripts/ci/x.py', 'scripts/ci/sub/y', 'scripts/cix.py', 'scripts/ci', 'scripts/c',
        'setup.cfg', 'setup.cfg.bak', 'x/setup.cfg', 'setup.cf', '.gitleaks.toml')}
    assert [path for path, hit in matches.items() if hit] == [
        'scripts/ci/x.py', 'scripts/ci/sub/y', 'setup.cfg', '.gitleaks.toml']


@pytest.mark.parametrize('entry', ['a/*', 'a/**/b', 'a?b', '[x]', 'a/[x]/**', '**', '/**', '*',
                                   'a/*/**', 'a/**/**', './a/**', 'a/../b', 'a//b', '/abs'])
def test_a_glob_or_unnormal_entry_is_refused_by_name(tmp, monkeypatch, capsys, entry):
    with pytest.raises(_git_half().GateError) as refused:
        _git_half().parse_gate_paths(f'setup.cfg\n{entry}\n')
    message = f'gate-paths entry {entry!r} is neither <dir>/** nor an exact repository path'
    assert str(refused.value) == message
    result, gh = _quiet_run(tmp, monkeypatch, capsys, gate_paths=entry)
    assert result.code == 1 and gh.calls == [] and result.err == [f'gate freshness: {message}']


@pytest.mark.parametrize('value', ['', '\n  \n'])
def test_a_value_with_no_entries_fails(tmp, monkeypatch, capsys, value):
    result, gh = _quiet_run(tmp, monkeypatch, capsys, gate_paths=value)
    assert result.code == 1 and gh.calls == []
    assert result.err == ['gate freshness: gate-paths names no entry']


@pytest.mark.parametrize('name, value, message', [
    ('call_budget', '0', "call-budget '0' is not a positive integer"),
    ('call_budget', '-1', "call-budget '-1' is not a positive integer"),
    ('call_budget', '01', "call-budget '01' is not a positive integer"),
    ('call_budget', '1.5', "call-budget '1.5' is not a positive integer"),
    ('call_budget', ' 12', "call-budget ' 12' is not a positive integer"),
    ('call_budget', '', "call-budget '' is not a positive integer"),
    ('dry_run', 'yes', "dry-run 'yes' is neither true nor false"),
    ('dry_run', 'True', "dry-run 'True' is neither true nor false"),
    ('check_coverage', '', "check-coverage '' is neither true nor false"),
    ('external_id', ' ', 'external-id is empty'),
])
def test_an_invalid_input_fails_naming_its_value(tmp, monkeypatch, capsys, name, value, message):
    result, gh = _quiet_run(tmp, monkeypatch, capsys, **{name: value})
    assert result.code == 1 and gh.calls == [] and result.err == [f'gate freshness: {message}']


def test_an_exact_entry_must_name_a_snapshot_file_whatever_a_head_holds(
        tmp, monkeypatch, capsys):
    world = World(tmp)
    world.commit('feat', 'the head adds the file', {'tools/lint.toml': 'x\n'})
    world.clone_checkout()
    snapshot = P.git(world.author, 'rev-parse', 'origin/main')
    result = run(world, monkeypatch, capsys, Gh({}), gate_paths=f'{P.GATE}tools/lint.toml')
    assert result.code == 1 and result.err == [
        f"gate freshness: gate-paths entry 'tools/lint.toml' names no file in main "
        f'{snapshot[:12]}']


def test_a_dir_entry_matching_no_file_is_accepted(tmp, monkeypatch, capsys):
    result, _ = _quiet_run(tmp, monkeypatch, capsys, gate_paths='docs/none/**\nsetup.cfg')
    assert result.code == 0
    assert result.out[-1] == ('gate freshness: written 0, reran 0, kept 0; evaluated 0/0 heads; '
                              '2 gate-paths entries')


def _heads(tmp, count, malformed=0):
    world = World(tmp)
    shas = [world.commit(f'b{n}', 'head', {f'{n}.py': '1\n'}, start=world.base)
            for n in range(count)]
    world.clone_checkout()
    listed = [P.pull_obj(n + 1, sha, f'b{n}') for n, sha in enumerate(shas)]
    listed += [P.pull_obj(9, 'A' * 40, 'bad')] * malformed
    return world, Gh({P.pulls(): [listed], **{P.pull(n + 1): P.head_of(sha)
                                              for n, sha in enumerate(shas)}})


def test_an_estimate_over_the_budget_publishes_nothing(tmp, monkeypatch, capsys):
    world, gh = _heads(tmp, 1, malformed=1)
    result = run(world, monkeypatch, capsys, gh, call_budget='18')
    assert result.code == 1 and len(gh.calls) == 1 and result.summary is None
    assert result.err == ['gate freshness: refusing to run -- 19 estimated calls exceed the '
                          'budget of 18; publishing nothing']


def test_an_estimate_at_the_budget_runs(tmp, monkeypatch, capsys):
    world, gh = _heads(tmp, 1, malformed=1)
    result = run(world, monkeypatch, capsys, gh, call_budget='19')
    assert result.code == 0 and len(gh.calls) == 3


def test_bot_paths_add_the_activity_pages_to_the_estimate(tmp, monkeypatch, capsys):
    world, gh = _heads(tmp, 1, malformed=1)
    result = run(world, monkeypatch, capsys, gh, call_budget='28',
                 bot_paths='bot@example.com setup.cfg')
    assert result.code == 1 and len(gh.calls) == 1
    assert result.err == ['gate freshness: refusing to run -- 29 estimated calls exceed the '
                          'budget of 28; publishing nothing']


def test_the_default_budget_holds_133_heads_and_refuses_134(tmp, monkeypatch, capsys):
    world, gh = _heads(tmp, 0, malformed=134)
    result = run(world, monkeypatch, capsys, gh)
    assert result.err == ['gate freshness: refusing to run -- 1207 estimated calls exceed the '
                          'budget of 1200; publishing nothing']
    world, gh = _heads(tmp / 'under', 0, malformed=133)
    assert run(world, monkeypatch, capsys, gh).code == 0


def _coverage(tmp, monkeypatch, capsys, extra, **inputs):
    world = World(tmp)
    workflow = P.WORKFLOW_TEXT + extra
    world.commit('main', 'tools', {P.WORKFLOW: workflow, 'tools/a/run.sh': '', 'docs/n.md': '',
                                   '.gitleaks.toml': '', 'docs/ü.md': ''})
    world.clone_checkout()
    gh = Gh({P.pulls(): [[]]})
    return run(world, monkeypatch, capsys, gh, **{'check_coverage': 'true', **inputs}), gh


def test_coverage_reads_the_snapshot_not_the_older_checkout(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.commit('main', 'docs', {'docs/n.md': ''})
    world.clone_checkout()
    world.commit('main', 'a workflow names docs',
                 {P.WORKFLOW: P.WORKFLOW_TEXT + '      - run: docs/n.md\n'})
    result = run(world, monkeypatch, capsys, Gh({}), check_coverage='true')
    assert result.code == 1 and result.err[0].startswith('gate-paths does not cover docs/n.md,')


def test_coverage_passes_when_gate_paths_cover_every_named_file(tmp, monkeypatch, capsys):
    result, _ = _coverage(tmp, monkeypatch, capsys, '      - run: tools/a/run.sh 3.13\n',
                          gate_paths=f'{P.GATE}tools/**')
    assert result.code == 0


def test_coverage_fails_naming_every_uncovered_token(tmp, monkeypatch, capsys):
    result, gh = _coverage(tmp, monkeypatch, capsys,
                           '      - run: gitleaks -c .gitleaks.toml tools/a ./docs/ü.md\n',
                           gate_paths='.github/workflows/**\nscripts/ci/**')
    assert result.code == 1 and gh.calls == []
    assert result.err == [
        f'gate-paths does not cover {token}, which a workflow names; add it to gate-paths or '
        'coverage-exempt' for token in ('.gitleaks.toml', 'docs/ü.md', 'setup.cfg', 'tools/a')] + [
        'gate freshness: 4 workflow reference(s) uncovered; publishing nothing']


def test_coverage_skips_exempt_tokens_and_comment_lines(tmp, monkeypatch, capsys):
    result, _ = _coverage(tmp, monkeypatch, capsys,
                          '      # python3 docs/n.md\n      - run: tools/a/run.sh\n',
                          gate_paths='.github/workflows/**\nscripts/ci/**',
                          coverage_exempt='setup.cfg  # read by discovery\n\ntools/a/run.sh #x')
    assert result.code == 0


def test_a_directory_token_is_covered_by_a_dir_entry_at_or_above_it(tmp, monkeypatch, capsys):
    for index, gate in enumerate(('tools/a/**', 'tools/**')):
        result, _ = _coverage(tmp / f'gate{index}', monkeypatch, capsys,
                              '      - run: lint tools/a\n', gate_paths=f'{P.GATE}{gate}')
        assert result.code == 0


def test_coverage_is_off_unless_asked(tmp, monkeypatch, capsys):
    for value, code in (('true', 1), ('false', 0), (None, 0)):
        result, _ = _coverage(tmp / str(value), monkeypatch, capsys, '      - run: docs/n.md\n',
                              check_coverage=value)
        assert result.code == code


def _action():
    return yaml.load((P.ROOT / 'publish/action.yml').read_text(encoding='utf-8'),
                     Loader=yaml.BaseLoader)


def test_the_action_step_takes_event_values_through_env_only():
    action = _action()
    assert action['runs']['using'] == 'composite'
    for step in action['runs']['steps']:
        assert '${{' not in step['run'], step['name']
        assert all(re.fullmatch(r'\$\{\{ (inputs\.[a-z-]+|github\.action_path) \}\}', value)
                   for value in step.get('env', {}).values())
    run_line = action['runs']['steps'][0]['run']
    assert run_line.startswith('python3 -I "$FRESHNESS_ACTION_PATH/../scripts/ci/'
                               'publish_freshness.py"')
    env = ' '.join(action['runs']['steps'][0]['env'].values())
    assert set(re.findall(r'inputs\.([a-z-]+)', env)) == set(action['inputs'])


def test_the_script_imports_nothing_beside_its_caller(tmp):
    poison = tmp / 'poison'
    poison.mkdir()
    for name in ('json', 're', 'publish_git', 'publish_github', 'gate_base_freshness',
                 'freshness_retry', 'freshness_bots'):
        (poison / f'{name}.py').write_text(
            f'open({str(tmp / "imported")!r}, "w").write("{name}")\n', encoding='utf-8')
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(('GITHUB_', 'FRESHNESS_'))}
    done = subprocess.run([sys.executable, '-I', str(P.ROOT / 'scripts/ci/publish_freshness.py')],
                          cwd=poison, env={**environment, 'PYTHONPATH': str(poison),
                                           'FRESHNESS_GATE_PATHS': 'setup.cfg'},
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1 and not (tmp / 'imported').exists()
    assert done.stderr == 'gate freshness: GITHUB_REPOSITORY None is not owner/name\n'


def test_the_readme_install_block_is_the_adoption_workflow():
    readme = (P.ROOT / 'README.md').read_text(encoding='utf-8')
    blocks = [block for block in re.findall(r'```yaml\n(.*?)```', readme, re.S)
              if 'Nitjsefnie-Actions/freshness/publish@' in block]
    assert len(blocks) == 1

    def unpinned(text):
        workflow = yaml.load(text, Loader=yaml.BaseLoader)
        for step in workflow['jobs']['publish-freshness']['steps']:
            step['uses'] = step['uses'].split('@')[0]
        return workflow
    assert unpinned(blocks[0]) == unpinned(ADOPTION)


def test_a_failed_pull_list_read_names_its_endpoint(tmp, monkeypatch, capsys):
    world = World(tmp)
    world.clone_checkout()
    result = run(world, monkeypatch, capsys, Gh({P.pulls(): FAIL}))
    assert result.err[-1] == ('gate freshness: cannot read pulls?state=open&base=main&per_page=100:'
                              ' HTTP 502: Bad Gateway')


def test_an_unknown_argument_prints_the_usage(capsys):
    for argv in (['--bogus'], ['--root'], ['--root', 'a', 'b']):
        assert P.load().main(['publish_freshness.py', *argv]) == 2
        assert capsys.readouterr().err == 'usage: publish_freshness.py [--root DIR]\n'
