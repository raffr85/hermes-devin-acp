"""The fake Devin CLI has to win over any real CLI, on every OS.

Gate A of the latency epic: ``tests/conftest.py`` used to place a bash shim named
``devin`` on PATH. POSIX resolves it, Windows never does (``shutil.which`` needs an
extension from PATHEXT), so the integration tests silently fell through to a real,
authenticated ``devin.EXE`` and the suite was neither repeatable nor free.

These tests pin the harness contract, not the plugin: whatever launcher the fixture
writes must be what PATH resolves to, and it must run without a POSIX shell.
"""

from __future__ import annotations

import os
import shutil
import subprocess


def test_fake_cli_is_what_path_resolves(fake_devin):
    resolved = shutil.which("devin")
    assert resolved is not None, "the fake CLI must be reachable through PATH"
    assert os.path.normcase(os.path.abspath(resolved)) == os.path.normcase(
        os.path.abspath(str(fake_devin.path))
    ), f"PATH resolved {resolved!r} instead of the fake CLI {fake_devin.path!r}"


def test_fake_cli_runs_without_a_posix_shell(fake_devin):
    resolved = shutil.which("devin")
    assert resolved is not None, "the fake CLI must be reachable through PATH"
    proc = subprocess.run(
        [resolved, "auth", "status"], check=False, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    # ``tester@example.com`` is the fake's fixture account; a real CLI never prints it.
    assert "tester@example.com" in proc.stdout, proc.stdout
