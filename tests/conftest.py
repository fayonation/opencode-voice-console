from __future__ import annotations

from pathlib import Path

import pytest

from opencode_voice_console import haru_voice


@pytest.fixture(autouse=True)
def _isolated_state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests out of the live haru-client.log the owner watches."""
    monkeypatch.setattr(haru_voice, "STATE_DIR", tmp_path / "state")
