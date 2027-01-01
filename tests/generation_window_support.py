"""Press Generate on a stand-in window, through the session's real operation.

The window's own collaborators stay doubles; the steps, their order and what
they do with the user's answers are the application layer's.
"""

from collections.abc import Callable
import sys
from types import MethodType, ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock


class GenerationWindow(SimpleNamespace):
    """A stand-in with its session's backend, store and settings, like the window."""

    @property
    def backend(self) -> Any:
        """Return the session's board backend."""
        return self.session.backend

    @property
    def store(self) -> Any:
        """Return the session's store."""
        return self.session.store

    @store.setter
    def store(self, store: Any) -> None:
        self.session.store = store

    @property
    def settings(self) -> dict[str, Any]:
        """Return the session's settings."""
        return self.session.settings

    @settings.setter
    def settings(self, settings: dict[str, Any]) -> None:
        self.session.settings = settings


def stand_in_session(mainwindow: ModuleType, **parts: Any) -> SimpleNamespace:
    """Return a session whose one real operation is Generate, its checks doubles."""
    session = SimpleNamespace(
        check_board=lambda _guard=None: None,
        generating=False,
        footprints=SimpleNamespace(wanted=False),
        count_order_number_placeholders=MagicMock(return_value=0),
        drc_findings=MagicMock(return_value=[]),
        backend=SimpleNamespace(
            info=lambda _guard=None: SimpleNamespace(file_name="board.kicad_pcb"),
            settings_dir=lambda: "settings",
        ),
        **parts,
    )
    session.open_generation = MethodType(
        mainwindow.PluginSession.open_generation, session
    )
    return session


def record_steps(window: Any) -> list[str]:
    """Make the window's progress a double; return the steps it is told of."""
    steps: list[str] = []

    def progress(text: str) -> None:
        if text.endswith("..."):
            steps.append(text[: -len("...")])

    window.progress = MagicMock(side_effect=progress)
    return steps


def answer_hooks(mainwindow: ModuleType, window: Any) -> None:
    """Run ``window.run_generate_hook(stage, environment)`` as the user's hooks.

    It returns whether the hook succeeded, and is looked up at each run, so a
    test can replace it.
    """
    hooks = sys.modules[mainwindow.HookRunResult.__module__]
    generation = sys.modules[mainwindow.Generation.__module__]

    def run(*, stage: str, env_updates: dict[str, str], **_options: Any) -> Any:
        succeeded = window.run_generate_hook(stage, env_updates)
        return hooks.HookRunResult(
            succeeded=succeeded, command=["hook"], returncode=0 if succeeded else 1
        )

    answer: Callable[..., Any] = run
    generation.run_configured_hook = answer
    window.run_generate_hook = MagicMock(return_value=True)
