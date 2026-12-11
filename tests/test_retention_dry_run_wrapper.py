"""`python -m sunrise_infrastructure.retention_dry_run` still works after the rename (row 3.9)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

import vless_shopbot_infrastructure.retention_dry_run as new_command
from sunrise_infrastructure import retention_dry_run as old_command


def test_the_old_command_says_the_new_name_and_runs_it_with_the_same_arguments(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(new_command, "main", lambda argv=None: calls.append(argv))
    old_command.main(["--days", "30", "--csv"])
    assert calls == [["--days", "30", "--csv"]]
    err = capsys.readouterr().err
    assert "python -m vless_shopbot_infrastructure.retention_dry_run" in err


@pytest.mark.slow
def test_the_old_module_runs_as_a_command():
    result = subprocess.run(
        [sys.executable, "-m", "sunrise_infrastructure.retention_dry_run", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        # The help text is Russian; Windows CI pipes default to cp1252. The command itself runs in Docker.
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "python -m vless_shopbot_infrastructure.retention_dry_run" in result.stderr
    assert "usage: python -m vless_shopbot_infrastructure.retention_dry_run" in result.stdout
