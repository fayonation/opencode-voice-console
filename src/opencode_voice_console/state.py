from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

from .opencode import Session


@dataclass
class ActiveSession:
    id: str
    title: str
    directory: str
    model: str


class SessionState:
    """Thread-safe active-session state shared by the UI and tool executor."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._active: ActiveSession | None = None

    def set(self, session: Session) -> None:
        with self._lock:
            self._active = ActiveSession(
                id=session.id,
                title=session.title,
                directory=session.directory,
                model=session.model_label,
            )

    def snapshot(self) -> ActiveSession | None:
        with self._lock:
            return self._active

    @property
    def id(self) -> str | None:
        with self._lock:
            return self._active.id if self._active else None
