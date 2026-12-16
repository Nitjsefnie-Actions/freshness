"""The branch checks' inputs from the calling step: required checks and the default branch."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_required_check_is_a_refusal(monkeypatch):
    monkeypatch.setenv('FRESHNESS_REQUIRED_CHECKS', ' \n')
    # --print-paths derives the set and stops: the refusal, with no fetch of origin.
    done = subprocess.run([sys.executable, str(ROOT / 'scripts/ci/gate_base_freshness.py'),
                           '--print-paths'], capture_output=True, text=True, check=False)
    assert done.returncode != 0
    assert 'names no required check' in done.stdout + done.stderr


def test_the_calling_step_names_the_default_branch(monkeypatch):
    import importlib.util
    monkeypatch.setenv('FRESHNESS_DEFAULT_BRANCH', 'master')
    spec = importlib.util.spec_from_file_location(
        'gate_base_freshness', ROOT / 'scripts/ci/gate_base_freshness.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.BASE_BRANCH == 'master'


def test_the_calling_step_reads_the_rules_through_the_retry_helper():
    import yaml
    for source, step, helper in (
            ('action.yml', None, '"$FRESHNESS_ACTION_PATH/scripts/ci/freshness_retry.py"'),
            ('.github/workflows/actionlint.yml', "Require this head to carry main's "
             'gate-defining commits', 'scripts/ci/freshness_retry.py')):
        document = yaml.load((ROOT / source).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
        steps = document['runs']['steps'] if step is None else next(
            job for job in document['jobs'].values())['steps']
        run = next(s['run'] for s in steps if step is None or s.get('name') == step)
        reads = [line for line in run.splitlines() if 'gh api' in line]
        assert reads and all(line.startswith(
            f'FRESHNESS_REQUIRED_CHECKS=$(python3 {helper} gh api "repos/$GITHUB_REPOSITORY/'
            'rules/branches/') for line in reads), (source, reads)
