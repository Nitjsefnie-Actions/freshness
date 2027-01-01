"""Module loader for the gate suites."""
import importlib.util
import sys
from pathlib import Path


def load(path, name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_gate():
    # It reads its inputs on import.
    sys.modules.pop('gate_base_freshness', None)
    return load(Path(__file__).resolve().parents[1] / 'scripts/ci/gate_base_freshness.py',
                'gate_base_freshness')
