"""Construct native records and real sessions without importing the plugin GUI."""

from dataclasses import replace
import importlib
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Optional

from . import swig_doubles
from .variant_native_support import (
    PACKAGE,
    Board,
    Snapshot,
    State,
    Variant,
    assembly,
    backend_api,
    native,
)

store_module_impl = importlib.import_module(f"{PACKAGE}.variant.store")
session_module = importlib.import_module(f"{PACKAGE}.variant.session")
swig_backend = importlib.import_module(f"{PACKAGE}.kicad_backend.swig")
app_session = importlib.import_module(f"{PACKAGE}.app.session")
settings_persistence = importlib.import_module(f"{PACKAGE}.core.settings_persistence")
Assignment = assembly.ResolvedAssignment


def _component(variant: str = "", lcsc: str = "C100", **changes: Any) -> Any:
    """Make a production component record with concise, consistent defaults."""
    return State(
        changes.pop("component_id", "component-1"),
        changes.pop("reference", "R1"),
        variant,
        lcsc=lcsc,
        assignment=changes.pop(
            "assignment", Assignment("valid" if lcsc else "empty", bool(variant), ())
        ),
        **changes,
    )


def _snapshot(
    store: Any,
    components: Optional[tuple[Any, ...]] = None,
    variants: tuple[str, ...] = ("", "A", "B"),
) -> Any:
    """Create the actual immutable all-variant snapshot, including its index."""
    if components is None:
        components = tuple(
            _component(name, lcsc)
            for name, lcsc in zip(variants, ("C100", "C200", "C300"))
        )
    return replace(Snapshot(components, variants), board_id=store.board_id)


def _parent(project: Path) -> Any:
    """Use a persisted settings document so reopening exercises real values."""
    path = project / "settings.json"
    parent = SimpleNamespace(
        settings=json.loads(path.read_text()) if path.exists() else {}
    )

    def save_settings(variant_patch: Any = None) -> None:
        saved = settings_persistence.save_settings_document(
            project, parent.settings, variant_patch
        )
        parent.settings.clear()
        parent.settings.update(saved)

    parent.save_settings = save_settings
    return parent


class SavedNativeBoard(Board):
    """A stateful board with a real saved path and independent unsaved fields."""

    def __init__(self, project: Path, name: str = "main") -> None:
        super().__init__()
        self.filename = project / f"{name}.kicad_pcb"
        if not self.filename.exists():
            self.filename.write_text("(kicad_pcb)\n", encoding="utf-8")

    def GetFileName(self) -> str:
        """Return the board identity used by the adapter and settings store."""
        return str(self.filename)


def board_session(board: Any, pcbnew: Any = None) -> Any:
    """Open ``board`` as the window does: the real SWIG backend and plugin session.

    ``pcbnew`` is the editor holding it, KiCad 10's by default; a test that
    replaces the editor's board changes its ``GetBoard``.
    """
    pcbnew = swig_doubles.editor(board) if pcbnew is None else pcbnew
    backend = swig_backend.SwigBackend(pcbnew, lock=backend_api.BoardLock())
    session = app_session.PluginSession(backend, SimpleNamespace(), SimpleNamespace())
    session.check_board()
    return session


def _store(project: Path, name: str = "main") -> Any:
    """Construct the real board-bound settings and supplier store."""
    return store_module_impl.VariantStore(
        _parent(project),
        str(project),
        board_session(SavedNativeBoard(project, name)).backend,
    )


def _native_session(
    project: Path,
    board: Any = None,
) -> tuple[ModuleType, Any, Any, Any, SavedNativeBoard]:
    """Exercise actual native reads, edits, sessions and row adapters together."""
    if board is None:
        board = SavedNativeBoard(project)
        board.parts[0].SetField("LCSC", "C100")
        for name, lcsc in (("A", "C200"), ("B", "C300")):
            board.parts[0].AddVariant(name).SetFieldValue("LCSC", lcsc)
    plugin = board_session(board)
    store = store_module_impl.VariantStore(
        _parent(project), str(project), plugin.backend
    )
    adapter = native.VariantNativeAdapter(
        board, variant_factory=Variant, lock=plugin.lock
    )
    session = session_module.VariantSession(plugin, store, adapter)
    return session_module, session, store, adapter, board


class Matrix:
    """The variant matrix's reads and writes of one board, without its session.

    Reads go through the plugin session over the SWIG backend, projected as
    ``VariantSession.read`` projects them; writes go through the native
    adapter, which checks them against such a read. ``pcbnew`` is the
    editor holding ``board``, as for ``board_session``.
    """

    def __init__(
        self,
        board: Any,
        board_id: str = "project-board",
        *,
        pcbnew: Any = None,
        variant_factory: Any = Variant,
    ) -> None:
        self.plugin = board_session(board, pcbnew)
        self.lock = self.plugin.lock
        self.board_id = board_id
        self.adapter = native.VariantNativeAdapter(
            board, variant_factory, lock=self.lock
        )

    def snapshot(self) -> Any:
        """Read the board again, as the matrix interprets it."""
        return assembly.assembly_snapshot(self.plugin.read_board(), self.board_id)

    def edits_needed(self, edits: Any) -> bool:
        """Check a batch against a fresh read, without writing."""
        return self.adapter.edits_needed(tuple(edits), self.snapshot)

    def apply_edits(self, edits: Any) -> Any:
        """Write a batch checked against a fresh read; return the read after it."""
        return self.adapter.apply_edits(tuple(edits), self.snapshot)
