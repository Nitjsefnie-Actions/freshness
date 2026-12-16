"""The retry helper: which failures it reruns, how long it pauses, and its command line."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import _util
from test_gate_base_freshness import MOVED_GATE, _advance_main, _fixture, _git
from test_gate_base_freshness import _load as _gate

ROOT = Path(__file__).resolve().parents[1]


def _pausing(monkeypatch, cure=None):
    """The retry helper's pauses, recorded rather than slept; cure ends the fault."""
    pauses = []

    def sleep(seconds):
        pauses.append(seconds)
        if cure:
            cure()
    module = _util.load(ROOT / 'scripts/ci/freshness_retry.py', 'freshness_retry')
    monkeypatch.setattr(module, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: 0.0))
    monkeypatch.setitem(module.BUDGET, 'left', 120.0)
    return pauses


def _load(monkeypatch):
    pauses = _pausing(monkeypatch)
    return sys.modules['freshness_retry'], pauses


@pytest.mark.parametrize('detail, expected', [
    ('gh: Server Error (HTTP 502)', True),
    ('HTTP 502: Bad Gateway', True),
    ('gh: API rate limit exceeded (HTTP 429)', True),
    ("fatal: unable to access 'https://github.com/o/r/': The requested URL returned error: 503",
     True),
    ("fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com",
     True),
    ('Get "https://api.github.com/x": dial tcp: lookup api.github.com: no such host', True),
    ('error connecting to api.github.com', True),
    ('Failed to connect to github.com port 443: Connection refused', True),
    ('read: connection reset by peer', True),
    ("Command '['gh', 'api']' timed out after 120 seconds", True),
    ('net/http: TLS handshake timeout', True),
    ('fetch-pack: unexpected disconnect while reading sideband packet\nfatal: early EOF', True),
    ('dial tcp: lookup api.github.com on 127.0.0.53:53: server misbehaving', True),
    ('Post "https://api.github.com/graphql": EOF', True),
    ('dial tcp 140.82.112.6:443: connect: network is unreachable', True),
    ('http2: client connection lost', True),
    ('error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: CANCEL (err 8)', True),
    ('net/http: request canceled (Client.Timeout exceeded while awaiting headers)', True),
    ("fatal: repository 'https://github.com/o/tls-handshake-timeout/' not found", False),
    ("fatal: '/w/HTTP500-eof/missing.git' does not appear to be a git repository", False),
    ('gh: Not Found (HTTP 404)', False),
    ('gh: Validation Failed (HTTP 422) after the request timed out', False),
    ("The requested URL returned error: 403", False),
    ("fatal: couldn't find remote ref refs/heads/main", False),
    ('fatal: remote error: upload-pack: not our ref ' + 'a' * 40, False),
    ("fatal: repository 'https://github.com/o/gone/' not found", False),
    ("fatal: '/tmp/missing.git' does not appear to be a git repository", False),
    ('[Errno 2] No such file or directory: gh', False),
])
def test_only_a_429_5xx_or_network_fault_is_transient(monkeypatch, detail, expected):
    module, _ = _load(monkeypatch)
    assert module.transient(detail) is expected


def _attempts(answers):
    calls = []

    def attempt():
        calls.append(None)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    return attempt, calls


def test_a_transient_failure_is_rerun_after_a_growing_pause(monkeypatch, capsys):
    module, pauses = _load(monkeypatch)
    attempt, calls = _attempts([OSError('HTTP 502'), OSError('connection reset'), 'read'])
    assert module.retry(attempt, 'read x', OSError) == 'read'
    assert (len(calls), pauses) == (3, [2, 4])
    assert capsys.readouterr().err.splitlines() == [
        'read x failed, retrying in 2s: HTTP 502',
        'read x failed, retrying in 4s: connection reset']


def test_a_transient_failure_stops_after_four_attempts(monkeypatch):
    module, pauses = _load(monkeypatch)
    attempt, calls = _attempts([OSError(f'HTTP 50{n}') for n in range(5)])
    with pytest.raises(OSError, match='HTTP 503'):
        module.retry(attempt, 'read x', OSError)
    assert (len(calls), pauses) == (4, [2, 4, 8])


def test_a_run_stops_retrying_once_its_budget_is_spent(monkeypatch):
    module, pauses = _load(monkeypatch)
    monkeypatch.setitem(module.BUDGET, 'left', 10)
    for calls in (3, 2, 2, 1):
        attempt, made = _attempts([OSError('HTTP 502')] * 4)
        with pytest.raises(OSError):
            module.retry(attempt, 'read x', OSError)
        assert len(made) == calls
    assert pauses == [2, 4, 2, 2]


def test_a_failed_attempt_s_own_time_is_charged_to_the_budget(monkeypatch):
    module, pauses = _load(monkeypatch)
    clock = iter(range(0, 1000, 50))  # each failed attempt takes 50 s
    monkeypatch.setattr(module.time, 'monotonic', lambda: next(clock))
    attempt, made = _attempts([OSError('HTTP 502')] * 4)
    with pytest.raises(OSError):
        module.retry(attempt, 'read x', OSError)
    assert (len(made), pauses) == (3, [2, 4])


def test_a_decisive_failure_or_an_uncaught_type_is_raised_at_once(monkeypatch):
    module, pauses = _load(monkeypatch)
    for error, caught in ((OSError('gh: Not Found (HTTP 404)'), OSError),
                          (ValueError('HTTP 502'), OSError)):
        attempt, calls = _attempts([error, 'read'])
        with pytest.raises(type(error)):
            module.retry(attempt, 'read x', caught)
        assert (len(calls), pauses) == (1, [])


def _command(tmp, failures, stderr):
    """A command failing `failures` times with stderr, then printing a line."""
    counter = Path(tmp) / 'count'
    script = Path(tmp) / 'command.py'
    script.write_text(
        'import sys\nfrom pathlib import Path\n'
        f'counter = Path({str(counter)!r})\n'
        'n = int(counter.read_text()) if counter.exists() else 0\n'
        'counter.write_text(str(n + 1))\n'
        f'if n < {failures}:\n'
        f'    sys.stderr.buffer.write({stderr.encode()!r})\n    sys.exit(1)\n'
        'sys.stdout.buffer.write(b"actionlint\\n")\n', encoding='utf-8')
    return [sys.executable, str(script)], counter


def test_the_command_line_reruns_a_transient_failure_and_keeps_stdout_clean(
        monkeypatch, capsys, tmp):
    module, pauses = _load(monkeypatch)
    command, counter = _command(tmp, 2, 'gh: Server Error (HTTP 502)\n')
    assert module.main(['freshness_retry.py', *command]) == 0
    captured = capsys.readouterr()
    assert (captured.out, counter.read_text(), pauses) == (
        'actionlint\n', '3', [2, 4])
    assert 'HTTP 502' in captured.err


def test_the_command_line_passes_a_decisive_failure_through_at_once(monkeypatch, capsys, tmp):
    module, pauses = _load(monkeypatch)
    command, counter = _command(tmp, 9, 'gh: Not Found (HTTP 404)\n')
    assert module.main(['freshness_retry.py', *command]) == 1
    assert capsys.readouterr() == ('', 'gh: Not Found (HTTP 404)\n')
    assert (counter.read_text(), pauses) == ('1', [])


def test_a_fetch_refused_once_is_retried_and_still_unshallows(tmp, monkeypatch):
    _, origin = _fixture(tmp)
    _advance_main(tmp, origin, 'ci: main moved', {'.github/workflows/actionlint.yml': MOVED_GATE})
    behind = Path(tmp) / 'behind'
    _git(tmp, 'clone', '--depth', '1', origin.as_uri(), str(behind))
    # A port nothing listens on: the fetch is refused at once, a transient fault.
    _git(behind, 'remote', 'set-url', 'origin', 'http://127.0.0.1:1/origin.git')
    module = _gate()
    pauses = _pausing(monkeypatch, lambda: _git(behind, 'remote', 'set-url', 'origin',
                                                origin.as_uri()))
    module.fetch_base(behind)
    assert pauses == [2]
    assert _git(behind, 'rev-parse', 'origin/main') == _git(origin, 'rev-parse', 'main')
    assert _git(behind, 'rev-parse', '--is-shallow-repository').strip() == 'false'


def test_a_fetch_from_no_repository_is_refused_without_a_retry(tmp, monkeypatch):
    # A path, as in a runner's checkout and its origin URL, naming a network fault decides nothing.
    parent = Path(tmp) / 'tls-handshake-timeout'
    parent.mkdir()
    repo, _ = _fixture(parent)
    _git(repo, 'remote', 'set-url', 'origin', str(parent / 'missing.git'))
    module = _gate()
    pauses = _pausing(monkeypatch)
    try:
        module.fetch_base(repo)
    except module.GateError as refusal:
        assert 'cannot fetch origin/main' in str(refusal)
    else:
        raise AssertionError('a fetch from no repository must refuse')
    assert pauses == []
