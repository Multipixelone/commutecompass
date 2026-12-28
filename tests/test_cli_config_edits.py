"""CLI config edits must reject bad documents before publishing any changes."""
from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from test_cli import synthetic_config  # noqa: F401

from commutecompass.cli import EXIT_CONFIG, cli


def _assert_rejected(path: Path, args: list[str]) -> None:
    before = path.read_bytes()
    inode = path.stat().st_ino
    result = CliRunner().invoke(cli, ["--config", str(path), "config", *args])
    assert result.exit_code == EXIT_CONFIG, result.output
    assert "SYNTHETIC_SECRET" not in result.output
    assert path.read_bytes() == before
    assert path.stat().st_ino == inode


@pytest.mark.parametrize("args", [
    pytest.param(["set", "prep.prep_minutes", "35"], id="set"),
    pytest.param(["unset", "prep.prep_minutes"], id="unset"),
    pytest.param(["reset"], id="preview"),
    pytest.param(["reset", "--yes"], id="reset"),
])
def test_malformed_toml(synthetic_config: Path, args: list[str]) -> None:  # noqa: F811
    # Duplicate keys can put the offending key name in the parser diagnostic.
    with synthetic_config.open("a") as file:
        file.write("SYNTHETIC_SECRET = 1\nSYNTHETIC_SECRET = 2\n")
    _assert_rejected(synthetic_config, args)


@pytest.mark.parametrize("args", [
    pytest.param(["unset", "prep.prep_minutes"], id="unset"),
    pytest.param(["reset", "--yes"], id="reset"),
])
def test_invalid_remaining_document(synthetic_config: Path, args: list[str]) -> None:  # noqa: F811
    with synthetic_config.open("a") as file:
        file.write('[monitoring]\nheartbeat_url = "ftp://example.invalid/SYNTHETIC_SECRET"\n')
    _assert_rejected(synthetic_config, args)


@pytest.mark.parametrize("args", [
    pytest.param(["set", "alarm.window.prep_advance_minutes", "15"], id="set"),
    pytest.param(["unset", "alarm.window.calendar_advance_minutes"], id="unset"),
    pytest.param(["reset", "--yes"], id="reset"),
])
def test_conflicting_advance_aliases(synthetic_config: Path, args: list[str]) -> None:  # noqa: F811
    with synthetic_config.open("a") as file:
        file.write("[alarm.window]\nprep_advance_minutes = 10\ncalendar_advance_minutes = 15\n")
    _assert_rejected(synthetic_config, args)


def test_reset_publishes_once(synthetic_config: Path) -> None:  # noqa: F811
    path = synthetic_config
    with path.open("a") as file:
        file.write("[alarm.window]\ncalendar_advance_minutes = 15\nsnooze_minutes = 8\n")
    path.chmod(0o640)
    before = tomllib.loads(path.read_text())
    with patch("os.replace", wraps=os.replace) as replace:
        result = CliRunner().invoke(cli, ["--config", str(path), "config", "reset", "--yes"])
    assert result.exit_code == 0, result.output
    replace.assert_called_once()
    assert Path(replace.call_args.args[1]) == path
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    after = tomllib.loads(path.read_text())
    assert "prep_minutes" not in after["prep"]
    assert "morning_run_time" not in after["scheduling"]
    assert "mode" not in after.get("notify", {})
    assert after["alarm"]["window"] == {"snooze_minutes": 8}
    assert after["paths"] == before["paths"]
