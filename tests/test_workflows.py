"""CI wiring of the freshness check: the actionlint job runs it, and the audit reads the action.

The step's own run-block text is executed against the real action.yml with
nothing faked: the wrapper the actionlint job generates is derived from the
shipped action, never retyped.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflow(name):
    path = ROOT / '.github/workflows' / name
    assert path.is_file(), f'missing workflow: {name}'
    return yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def _named_run(steps, name):
    runs = [step['run'] for step in steps if step.get('name') == name]
    assert len(runs) == 1, f'expected exactly one step named {name!r}'
    return runs[0]


def test_workflow_audit_includes_composite_metadata(tmp):
    del tmp
    workflow = _workflow('actionlint.yml')
    assert workflow['permissions'] == {'contents': 'read'}
    assert workflow['on']['push'] == {'branches': ['main']}
    steps = workflow['jobs']['actionlint']['steps']
    # The ported checks follow setup-python directly, on the interpreter it
    # put on PATH; a stale, mis-scoped head never pays for the installs.
    setup = next(index for index, step in enumerate(steps)
                 if step.get('uses', '').startswith('actions/setup-python@'))
    checks = ['Check no tracked file carries a merge-conflict marker',
              "Require this head to carry main's gate-defining commits"]
    ported = steps[setup + 1:setup + 3]
    assert [step.get('name') for step in ported] == checks, 'must follow setup-python directly'
    assert [set(s) for s in ported] == [{'name', 'run'}, {'name', 'env', 'run'}]
    marker = ported[0]['run']
    assert "git grep -nI -E '^(<{7}( |$)|>{7}( |$)|={7}$)' -- ." in marker
    assert '${{' not in marker
    assert ported[1]['run'].endswith(
        '\nexport FRESHNESS_REQUIRED_CHECKS\npython3 scripts/ci/gate_base_freshness.py\n')

    def _run_of(name):
        return next(step['run'] for step in steps if step.get('name') == name)

    def _line(run, start):
        lines = [line.strip() for line in run.splitlines() if line.strip().startswith(start)]
        assert len(lines) == 1, (start, lines)
        return lines[0]

    actionlint_run = _run_of('actionlint')
    assert _line(actionlint_run, './actionlint ') == (
        './actionlint -color .github/workflows/*.yml "$RUNNER_TEMP/freshness-action-workflow.yml"'
        ' "$RUNNER_TEMP/freshness-publish-workflow.yml"'), (
        'the audit must read every generated wrapper, not only the workflows')
    assert "python - <<'PYTHON'" in actionlint_run, (
        'the wrapper is generated in the step, never a committed copy')
    assert _line(_run_of('zizmor'), 'zizmor ') == (
        'zizmor --no-progress action.yml publish/action.yml .github/workflows/ || status=$?')


# The actionlint step derives its lint input from each shipped action, never a
# hand-kept copy: the step's own generation code is executed against the
# real actions and every wrapper it writes is pinned here.
def test_the_generated_wrapper_mirrors_the_composite_action(tmp):
    step = _named_run(_workflow('actionlint.yml')['jobs']['actionlint']['steps'],
                      'actionlint')
    heredoc = step.split("python - <<'PYTHON'\n", 1)[1].split('\nPYTHON\n', 1)[0]
    staging = Path(tmp) / 'stage'
    (staging / 'publish').mkdir(parents=True)
    for source in ('action.yml', 'publish/action.yml'):
        (staging / source).write_text(
            (ROOT / source).read_text(encoding='utf-8'), encoding='utf-8')
    wrapper_dir = Path(tmp) / 'runner-temp'
    wrapper_dir.mkdir()
    environment = dict(os.environ)
    environment['RUNNER_TEMP'] = str(wrapper_dir)
    subprocess.run([sys.executable, '-c', heredoc], cwd=staging,
                   env=environment, check=True, capture_output=True, text=True)
    loader = yaml.BaseLoader
    assert sorted(path.name for path in wrapper_dir.iterdir()) == [
        'freshness-action-workflow.yml', 'freshness-publish-workflow.yml']
    for source, uses, name in (('action.yml', './', 'freshness-action-workflow.yml'),
                               ('publish/action.yml', './publish',
                                'freshness-publish-workflow.yml')):
        action = yaml.load((staging / source).read_text(encoding='utf-8'), Loader=loader)
        wrapper = yaml.load((wrapper_dir / name).read_text(encoding='utf-8'), Loader=loader)
        inputs = {key: {'description': spec['description'], 'type': 'string'}
                  for key, spec in action['inputs'].items()}
        assert wrapper['on'] == {'workflow_dispatch': {'inputs': inputs}}
        assert wrapper['permissions'] == {}
        assert wrapper['jobs']['action']['runs-on'] == 'ubuntu-latest'
        steps = wrapper['jobs']['action']['steps']
        assert steps[0] == {'uses': uses}
        assert steps[1:] == action['runs']['steps'], (
            'the wrapper carries the composite steps verbatim so actionlint '
            'reads the action, not a retyped copy')


# A head one records-only commit behind main is red without the paths the step leaves out,
# read from the step itself, and fresh with them; a record whose check reads the head's copy
# stays red.
@pytest.mark.parametrize('record, left_out', [('.github/test-times.json', True),
                                              ('.github/ci-thresholds.json', True),
                                              ('.github/size-baseline.json', False),
                                              ('.github/comment-share.json', False)])
def test_a_records_only_commit_on_main_stales_a_head_only_for_a_kept_record(tmp, record,
                                                                            left_out):
    steps = _workflow('actionlint.yml')['jobs']['actionlint']['steps']
    name = "Require this head to carry main's gate-defining commits"
    step_env = next(step['env'] for step in steps if step.get('name') == name)
    repo, origin, other = (Path(tmp) / name for name in ('repo', 'origin.git', 'other'))

    def git(cwd, *arguments):
        subprocess.run(['git', '-C', str(cwd), *arguments], check=True, capture_output=True)

    def identify(clone):
        for key, value in (('user.name', 'fixture'), ('user.email', 'fixture@example.com'),
                           ('commit.gpgsign', 'false')):
            git(clone, 'config', key, value)
    git(tmp, 'init', '-q', '-b', 'main', str(repo))
    identify(repo)
    for name in subprocess.run(['git', 'ls-files'], cwd=ROOT, check=True, capture_output=True,
                               text=True).stdout.splitlines():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes((ROOT / name).read_bytes())
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'base: seed')
    git(tmp, 'clone', '-q', '--bare', str(repo), str(origin))
    git(repo, 'remote', 'add', 'origin', str(origin))
    git(tmp, 'clone', '-q', str(origin), str(other))
    identify(other)
    with open(other / record, 'a', encoding='utf-8', newline='\n') as handle:
        handle.write('\n')
    git(other, 'commit', '-qam', 'chore(ratchet): update the records')
    git(other, 'push', '-q', 'origin', 'main')
    script = [sys.executable, str(ROOT / 'scripts/ci/gate_base_freshness.py'), '--root', str(repo)]
    environment = {key: value for key, value in os.environ.items()
                   if key != 'FRESHNESS_EXCLUDE_PATHS'} | {'GITHUB_EVENT_NAME': 'pull_request'}
    stale = subprocess.run(script, env=environment, capture_output=True, text=True, check=False)
    assert stale.returncode == 1 and record in stale.stdout, stale.stdout + stale.stderr
    fresh = subprocess.run(script, capture_output=True, text=True, check=False, env={
        **environment, 'FRESHNESS_EXCLUDE_PATHS': step_env['FRESHNESS_EXCLUDE_PATHS']})
    expected = (0, False) if left_out else (1, True)
    assert (fresh.returncode, record in fresh.stdout) == expected, fresh.stdout + fresh.stderr


def test_the_freshness_files_are_shipped():
    required = [
        'action.yml', 'SECURITY.md', '.github/workflows/actionlint.yml',
        '.github/workflows/pr-gate.yml', '.gitleaks.toml', 'requirements-actionlint.txt',
        'scripts/ci/gate_base_freshness.py', 'scripts/ci/freshness_reach.py',
        'scripts/ci/freshness_workflows.py', 'scripts/ci/freshness_retry.py',
        'scripts/ci/freshness_bots.py',
        'tests/test_gate_base_freshness.py',
        'tests/test_freshness_reach.py', 'tests/test_freshness_required_checks.py']
    ignore = (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
    assert ignore[0] == '*'
    for name in required:
        assert (ROOT / name).is_file(), f'missing repository policy: {name}'
        assert f'!{name}' in ignore, f'{name} must be shipped'
    security = (ROOT / 'SECURITY.md').read_text(encoding='utf-8')
    assert 'https://github.com/Nitjsefnie-Actions/freshness/security/advisories/new' in security
    assert '[SECURITY.md](SECURITY.md)' in (ROOT / 'README.md').read_text(encoding='utf-8')
