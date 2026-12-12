from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from opencode_voice_console import haru_voice, housekeeping


@pytest.fixture(autouse=True)
def _isolated_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests out of live logs, WAVs and turn databases.

    `housekeeping.STATE` is imported by value in a few modules, so patch every
    binding rather than only the environment variable.
    """
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(haru_voice, "STATE_DIR", state)
    monkeypatch.setattr(housekeeping, "STATE", state)
    for name in ("local_voice", "web_backend"):
        module = importlib.import_module(f"opencode_voice_console.{name}")
        monkeypatch.setattr(module, "STATE", state)
