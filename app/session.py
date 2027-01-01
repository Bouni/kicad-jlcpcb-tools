"""The plugin's state and operations, for a view to hold.

``PluginSession`` owns the board backend, the snapshot it last read, the
project's store and the settings. Its operations are delegated to one
module per area; this module keeps what they share: reading the board,
writing a batch, and reporting what goes wrong.

It runs on the thread that calls it, like the backend: on the wx main
thread under KiCad.
"""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
import logging
from typing import TYPE_CHECKING, Any, Optional, Protocol

from ..kicad_backend import (
    BoardBackend,
    BoardInfo,
    BoardLock,
    BoardSnapshot,
    ComponentEdit,
    untrusts_board,
)
from ..lcsc import Lcsc
from .assignments import Assignments, Outcome, TypedPart
from .footprints import Footprints
from .notify import Notice, Notifier
from .preferences import Preferences

if TYPE_CHECKING:
    from ..fabrication import Fabrication
    from ..generation_review import Finding
    from .generation import Generation, ImpedanceReview
    from .variants import VariantCache, VariantSession

logger = logging.getLogger(__name__)


def failure_text(error: BaseException, label: str) -> str:
    """Word a failed write for the user, headed by what they asked for.

    An error after which the board is not trusted keeps its own words, as
    ``PluginSession.report`` shows it: it says what happened to the board.
    """
    if untrusts_board(error):
        return str(error)
    return f"Unable to {label}: {error}"


class Catalog(Protocol):
    """The parts library, as the session reads it."""

    def available(self) -> bool:
        """Return whether a parts catalog is ready to read."""
        ...

    def updating(self) -> bool:
        """Return whether Update library is rewriting the catalog."""
        ...

    def part_details(self, part: Lcsc) -> dict[str, Any]:
        """Return the catalog's facts for a part, empty when it lists none.

        Raise sqlite3.Error or OSError when the catalog cannot be read.
        """
        ...

    def data_folder(self) -> str:
        """Return the folder that holds the library's databases."""
        ...

    def part_preference(self, footprint: str, value: str) -> Optional[str]:  # noqa: UP045
        """Return the part remembered for a footprint and value, if any."""
        ...

    def save_part_preferences(self, preferences: Sequence[tuple[str, str, str]]) -> int:
        """Remember parts by footprint and value; return how many changed."""
        ...

    def forget_part_preferences(
        self, preferences: Sequence[tuple[str, str, str]]
    ) -> int:
        """Forget parts by footprint and value where the preference names them.

        Return how many footprint and value pairs had one.
        """
        ...


class PluginSession:
    """The board, the project's assignments and the catalog, behind plain calls.

    ``store`` is the project's parts store, None while project storage is
    unavailable; ``settings`` are the plugin's settings. ``check``, if
    given, checks the board further once the lock admits it: it is called
    with what the backend just read, and raises BoardChanged for a board
    the plugin refuses.
    """

    def __init__(
        self,
        backend: BoardBackend,
        notifier: Notifier,
        catalog: Catalog,
        *,
        check: Optional[Callable[[BoardInfo], None]] = None,  # noqa: UP045
    ) -> None:
        self.backend = backend
        self.notifier = notifier
        self.catalog = catalog
        self.store: Optional[Any] = None  # noqa: UP045
        self.settings: dict[str, Any] = {}
        self.board: Optional[BoardSnapshot] = None  # noqa: UP045
        self.generating = False
        self._check = check
        self.assignments = Assignments(self)
        self.preferences = Preferences(self)
        self.footprints = Footprints(self)

    @property
    def lock(self) -> BoardLock:
        """The backend's board lock, which names the board the session edits.

        It is the backend's own, so the session and the backend cannot hold
        different locks: whichever trips it refuses the board for both.
        """
        return self.backend.lock

    # The board

    def check_board(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> None:
        """Raise BoardChanged unless the board is still the one this session edits.

        The lock is asked first: once it is tripped, the board is refused
        with the lock's reason before anything looks at it again. Then the
        backend names the open board, which must be the lock's, and the
        ``check`` the session was given checks it further. A check that
        fails trips the lock, so the board is refused until the plugin is
        reopened.

        ``guard`` goes to the backend's ``info``, for a caller that can be
        closed while KiCad answers. It raises an error of its own rather than
        BoardChanged: the caller is gone, not the board, so the lock is not
        tripped.
        """
        with self.lock.watch():
            self.lock.check()
            info = self.backend.info(guard)
            self.lock.admit(info.board_token)
            if self._check is not None:
                self._check(info)

    def _hold(self, snapshot: BoardSnapshot) -> BoardSnapshot:
        """Hold a snapshot, refusing one of another board."""
        self.lock.admit(snapshot.info.board_token)
        self.board = snapshot
        return snapshot

    def read_board(self) -> BoardSnapshot:
        """Read the board again, after checking it, and hold the snapshot.

        A read that fails as the board check does trips the lock as it does.
        """
        with self.lock.watch():
            self.check_board()
            return self._hold(self.backend.snapshot())

    def held_board(self) -> BoardSnapshot:
        """Return the snapshot last read, once the board is checked.

        A single lookup answers from it: reading the whole board for each
        one would cost a full read per part.
        """
        self.check_board()
        return self.board if self.board is not None else self.read_board()

    def read_for(self, action: str) -> Optional[BoardSnapshot]:  # noqa: UP045
        """Read the board for an operation, or report why it stops before writing.

        None means the operation stops; a notice says why, as ``report``
        gives it. A failed read that leaves the lock as it was names
        ``action`` and says nothing was changed, unlike a batch written and
        then not read again, which ``apply`` reports.
        """
        try:
            return self.read_board()
        except Exception as error:
            self.report(
                error,
                f"Unable to {action}: the PCB could not be read, so nothing "
                f"was changed ({error}).",
            )
            return None

    def apply(
        self,
        label: str,
        edits: Sequence[ComponentEdit],
        *,
        recheck: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> bool:
        """Write one batch as one undo step and hold the board as it now reads.

        Return whether the board holds the batch; a batch that changes
        nothing is not written, since KiCad marks the board modified for
        every write it wraps. ``recheck``, if given, runs once a write is
        known to be needed, and stops it by raising. Problems are reported
        as ``report`` reports them, worded by ``label``.
        """
        try:
            self.check_board()
            if self.generating:
                raise RuntimeError("Finish generation before editing part assignments.")
            if not self.backend.edits_needed(edits):
                return True
            if recheck is not None:
                recheck()
            self._hold(self.backend.apply(label, edits))
        except Exception as error:
            self.report(error, failure_text(error, label))
            return False
        return True

    def select(self, keys: Collection[str]) -> None:
        """Select footprints in the PCB editor, in place of what it has selected.

        The board is checked first, as for an edit. A selection that then
        fails is only logged, since nothing rests on it.
        """
        self.check_board()
        try:
            self.backend.select(keys)
        except Exception as error:
            logger.warning("Could not select PCB footprints: %s", error)

    def open_variants(self, cache: "VariantCache") -> "VariantSession":
        """Open a variant matrix session over the project's variant store."""
        from .variants import VariantSession

        return VariantSession(self, cache)

    def open_generation(
        self,
        fabrication: "Fabrication",
        variants: Optional["VariantSession"] = None,  # noqa: UP045
        *,
        impedance: Optional["ImpedanceReview"] = None,  # noqa: UP045
        run_drc: Optional[Callable[[], "list[Finding]"]] = None,  # noqa: UP045
    ) -> "Generation":
        """Open one run of Generate; see ``Generation`` for its steps."""
        from .generation import Generation

        return Generation(
            self,
            fabrication,
            variants,
            impedance=impedance,
            run_drc=run_drc or self.drc_findings,
        )

    def drc_findings(self) -> "list[Finding]":
        """Save and check the board if the settings force it; see ``forced_drc``."""
        from .drc import forced_drc

        return forced_drc(self)

    def count_order_number_placeholders(self) -> int:
        """Count the board's order and serial number placeholders."""
        self.check_board()
        return self.backend.count_order_number_placeholders()

    def write(
        self,
        label: str,
        edits: Sequence[ComponentEdit],
        check: Optional[Callable[[BoardSnapshot], None]] = None,  # noqa: UP045
    ) -> BoardSnapshot:
        """Write one batch as one undo step and hold the board as it now reads.

        Unlike ``apply`` it reports nothing: what stops the write is raised,
        for a caller that shows it itself. A batch that changes nothing is
        not written. ``check`` is the backend's: it sees the board inside the
        undo step, before anything is written.
        """
        with self.lock.watch():
            self.check_board()
            return self._hold(self.backend.apply(label, edits, check=check))

    def report(self, error: BaseException, text: str = "") -> None:
        """Tell the view about the error an operation stopped on.

        An error after which the board is not trusted gives a blocking
        notice in its own words and trips the lock (see ``BoardLock.note``),
        so the board is refused until the plugin is reopened. Any other error
        is shown with ``text``.
        """
        if self.lock.note(error):
            self.notifier.notice(Notice(str(error), error, blocking=True))
        else:
            self.notifier.notice(Notice(text or str(error), error))

    # Assignments

    def assign(
        self,
        assignments: Mapping[str, str],
        *,
        details: Optional[Mapping[str, Mapping[str, Any]]] = None,  # noqa: UP045
        remember: bool = False,
        require_catalog: bool = True,
    ) -> Outcome:
        """Assign LCSC numbers by reference; see ``Assignments.assign``."""
        return self.assignments.assign(
            assignments,
            details=details,
            remember=remember,
            require_catalog=require_catalog,
        )

    def assign_selected(
        self, references: Sequence[str], lcsc: str, part_type: str, stock: object
    ) -> Outcome:
        """Assign the part chosen in the part selector; see ``Assignments``."""
        return self.assignments.assign_selected(references, lcsc, part_type, stock)

    def check_typed_part(self, lcsc: str) -> Optional[TypedPart]:  # noqa: UP045
        """Look a typed number up before it is assigned; see ``Assignments``."""
        return self.assignments.check_typed_part(lcsc)

    def clear(self, references: Sequence[str]) -> Outcome:
        """Clear the LCSC numbers of these references; see ``Assignments``."""
        return self.assignments.clear(references)

    def toggle(self, references: Sequence[str], *, bom: bool, pos: bool) -> Outcome:
        """Toggle these references' exclusions together; see ``Assignments``."""
        return self.assignments.toggle(references, bom=bom, pos=pos)

    def set_exclusions(
        self,
        references: Sequence[str],
        *,
        exclude_from_bom: Optional[bool] = None,  # noqa: UP045
        exclude_from_pos: Optional[bool] = None,  # noqa: UP045
    ) -> Outcome:
        """Set these references' exclusions; see ``Assignments.set_exclusions``."""
        return self.assignments.set_exclusions(
            references,
            exclude_from_bom=exclude_from_bom,
            exclude_from_pos=exclude_from_pos,
        )

    # Part preferences

    def remember(self, preferences: Iterable[tuple[str, str, str]]) -> Outcome:
        """Remember parts by footprint and value; see ``Preferences.remember``."""
        return self.preferences.remember(preferences)

    def save_preferences(self, references: Sequence[str]) -> Outcome:
        """Remember these references' parts; see ``Preferences.save``."""
        return self.preferences.save(references)

    def apply_preferences(self, references: Sequence[str]) -> Outcome:
        """Assign these references their remembered parts; see ``Preferences``."""
        return self.preferences.apply(references)

    def fill_empty_assignments(self, *, skip: Collection[str] = ()) -> Outcome:
        """Fill empty assignments from part preferences; see ``Preferences``."""
        return self.preferences.fill_empty(skip=skip)
