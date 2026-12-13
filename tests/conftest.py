"""Fixtures: load cleanup.py fresh as a module and call its main() in-process."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLEANUP = ROOT / "disk-cleanup" / "cleanup.py"


def load(path: Path = CLEANUP):
    name = f"_cleanup_{os.getpid()}_{len(sys.modules)}"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def run_main(monkeypatch, capsys):
    """Call main() with argv; return (exit code, stdout, stderr)."""
    def _run(path: Path, *argv: str):
        mod = load(path)
        monkeypatch.setattr(sys, "argv", [str(path), *argv])
        try:
            code = mod.main()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
        out = capsys.readouterr()
        return code, out.out, out.err
    return _run
