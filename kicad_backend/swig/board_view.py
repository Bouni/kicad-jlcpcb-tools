"""Show the open board as one design variant, in a detached copy of it.

Selecting a variant on the open board would change what the PCB editor shows.
Here the board's content is parsed into a board of its own, and that one is
switched to the variant.
"""

from collections.abc import Callable, Iterable, Iterator, Sequence
import hashlib
from operator import getitem
from typing import Any, Optional

from .. import BOARD_REPLACED, BackendError, BoardChanged, Unsupported
from ..guards import Check, guarded, unguarded
from ..records import BoardLayers, CopperFacts, CopperLand, CopperTrack, GerberJob
from .board_items import collection_items
from .copper import read_copper_facts
from .detached import copy_settings, empty_board, parse_board, release
from .fab import export_drill, export_gerbers
from .layer_plots import SwigLayerPlotter
from .net_classes import read_net_classes
from .read import board_identity, read_layers
from .zones import mark_refill, refill_marked, zones_filled

_PLOTTED_ITEMS = ("GetFootprints", "GetTracks", "GetDrawings", "Zones")
# What KiCad adds around an item's copper in x and y, by mask or paste layer.
_Margins = dict[int, tuple[int, int]]
# Makes one read of a board: takes what to call for it, and the arguments.
_Read = Callable[..., Any]
# How a dimension is drawn: the units of its text, the text, its lines' outlines.
_Drawn = tuple[int, str, str]
# How far an outline KiCad works out may be off a round end of a line.
_DRAWN_ERROR_NM = 5_000


def _digest(content: str) -> str:
    """Identify a board's written content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _board_content(board: Any, pcbnew: Any, check: Check = unguarded) -> str:
    """Format a board without synchronizing its project or font files."""
    header = (
        f"(kicad_pcb (version {int(pcbnew.SEXPR_BOARD_FILE_VERSION)}) "
        f'(generator "pcbnew") (generator_version "{pcbnew.GetMajorMinorVersion()}")'
    )
    with empty_board(pcbnew) as context:
        check()
        copy_settings(board, context, check)
        # KiCad 10's formatter retains a board for layer names/copper count and
        # group validation. Initialize it on the disposable context because
        # FormatBoardToFormatter also adds/removes embedded fonts. Format then
        # writes the actual source, rebuilding group membership from that source.
        writer = pcbnew.PCB_IO_KICAD_SEXPR()
        writer.FormatBoardToFormatter(pcbnew.STRING_FORMATTER(), context)
        formatter = pcbnew.STRING_FORMATTER()
        writer.SetOutputFormatter(formatter)
        check()
        writer.Format(board)
        return header + formatter.GetString() + ")"


def _ordered_content(board: Any, pcbnew: Any, variant: str) -> str:
    """Format a board's settings and items, with the items in the board's own order.

    Of its design variants, only ``variant`` is written.

    KiCad's writer sorts the tracks by the numbers of their nets, which differ
    from one time a board is opened to the next. Tracks drawn in another order
    can change single pixels where they overlap, and a user approves an image of
    controlled impedance to the pixel.
    """
    header = pcbnew.STRING_FORMATTER()
    with empty_board(pcbnew) as settings:
        copy_settings(board, settings)
        if variant:
            settings.AddVariant(variant)
            description = board.GetVariantDescription(variant)
            settings.SetVariantDescription(variant, description)
        # This one gives up its own output, which the items are read back from.
        pcbnew.PCB_IO_KICAD_SEXPR().FormatBoardToFormatter(header, settings)
    writer = pcbnew.PCB_IO_KICAD_SEXPR()
    items = []
    for collection in _PLOTTED_ITEMS:
        for item in collection_items(board, collection):
            writer.Format(item)
            items.append(str(writer.GetStringOutput(True)).strip())
    return "\n".join((str(header.GetString()).strip()[:-1], *items, ")"))


def _text_variables(clone: Any) -> tuple[tuple[str, str], ...]:
    """Read live project variables through the clone without changing the source."""
    clone.SynchronizeProperties()
    return tuple(
        sorted(
            (str(key), str(value)) for key, value in dict(clone.GetProperties()).items()
        )
    )


def _reader(guard: Callable[[], None] = unguarded) -> _Read:
    """Return a call that makes one read of a board, right after ``guard`` ran."""

    def read(native: Callable[..., Any], *args: Any) -> Any:
        guard()
        return native(*args)

    return read


_read_copy = _reader()


def _uncast_items(container: Any, read: _Read) -> Iterator[Any]:
    """Yield the items of one of KiCad's containers, not cast to their own class."""
    for index in range(read(len, container)):
        yield read(getitem, container, index)


def _uuid(item: Any, read: _Read) -> str:
    """Return the UUID a board item is saved with."""
    return str(read(read(getattr, item, "m_Uuid").AsString))


def _xy(point: Any, read: _Read) -> tuple[int, int]:
    """Return a point's coordinates, which can be the board's own and not a copy."""
    return int(read(getattr, point, "x")), int(read(getattr, point, "y"))


def _shapes_with_mask_openings(
    container: Any, pcbnew: Any, read: _Read
) -> Iterator[Any]:
    """Yield the shapes KiCad draws in copper and opens the solder mask over.

    Only those are cast to their own class, which costs more than the rest and
    fails for a class KiCad's bindings lack.
    """
    for item in _uncast_items(container, read):
        copper = read(item.GetLayer) in (pcbnew.F_Cu, pcbnew.B_Cu)
        if copper and str(read(item.GetClass)) == "PCB_SHAPE":
            shape = read(item.Cast)
            if read(shape.HasSolderMask):
                yield shape


def _items_with_margins(
    board: Any, pcbnew: Any, read: _Read = _read_copy
) -> Iterator[tuple[tuple[Any, ...], Any]]:
    """Yield each item KiCad plots by a mask or paste margin, and a key to it.

    A copy's item has the key of the one it was copied from. The UUID is not
    enough on a board a script has changed, such as a panel that repeats a part.
    KiCad gives such items UUIDs of their own only when it next opens the board.
    """
    for item in _uncast_items(read(board.Tracks), read):
        track = read(item.Cast)
        if isinstance(track, pcbnew.PCB_VIA):
            sides = (pcbnew.F_Mask, pcbnew.B_Mask)
            opened = any(read(track.IsOnLayer, side) for side in sides)
        else:
            opened = read(track.HasSolderMask)
        if opened:
            yield (_uuid(track, read), *_xy(read(track.GetStart), read)), track
    for shape in _shapes_with_mask_openings(read(board.Drawings), pcbnew, read):
        yield (_uuid(shape, read),), shape
    for part in _uncast_items(read(board.Footprints), read):
        owner = (_uuid(part, read), *_xy(read(part.GetPosition), read))
        for pad in _uncast_items(read(part.Pads), read):
            yield (*owner, _uuid(pad, read)), pad
        graphics = read(part.GraphicalItems)
        for shape in _shapes_with_mask_openings(graphics, pcbnew, read):
            yield (*owner, _uuid(shape, read)), shape


def _margins(item: Any, pcbnew: Any, read: _Read = _read_copy) -> _Margins:
    """Read the margins KiCad plots an item with now, in x and in y.

    A via has two others. Up to KiCad 10.0.8 its margin is the board's, except
    where mask webs have a minimum width: there KiCad takes it for a track.
    """
    if not isinstance(item, pcbnew.PAD):  # It has the same on either side.
        margin = int(read(item.GetSolderMaskExpansion))
        if isinstance(item, pcbnew.PCB_VIA):
            as_track = int(read(pcbnew.PCB_TRACK.GetSolderMaskExpansion, item))
            return {pcbnew.F_Mask: (margin, as_track)}
        return {pcbnew.F_Mask: (margin, margin)}
    margins = {}
    for layer in (pcbnew.F_Mask, pcbnew.B_Mask):
        if read(item.IsOnLayer, layer):
            margin = int(read(item.GetSolderMaskExpansion, layer))
            margins[layer] = (margin, margin)
    for layer in (pcbnew.F_Paste, pcbnew.B_Paste):
        if read(item.IsOnLayer, layer):
            margins[layer] = _xy(read(item.GetSolderPasteMargin, layer), read)
    return margins


def _board_margins(
    board: Any, pcbnew: Any, guard: Callable[[], None]
) -> dict[tuple[Any, ...], list[_Margins]]:
    """Read the margins of the open board's items, by the items' keys.

    KiCad works them out from the project's custom rules, which it loads as it
    opens a board. A parsed copy has none. Loading them into one leaves KiCad's
    DRC tests with a pointer to it, and KiCad can crash on that once the copy
    is released.
    """
    read = _reader(guard)
    found: dict[tuple[Any, ...], list[_Margins]] = {}
    for key, item in _items_with_margins(board, pcbnew, read):
        found.setdefault(key, []).append(_margins(item, pcbnew, read))
    return found


def _in_order(margins: Iterable[_Margins]) -> list[Any]:
    """Sort the margins of items with one key, which a copy can hold reordered."""
    return sorted(sorted(of_item.items()) for of_item in margins)


def _paste_rule(
    exact: set[tuple[int, int]], limited: set[tuple[int, int]]
) -> tuple[int, float]:
    """Find a length and a share of the size that give the margins read.

    Both sets hold sizes with their margins. A ``limited`` one is KiCad's limit
    for the size, so there the two can also give less.
    """
    if not exact:
        return 0, -0.5
    (size, margin), (other, wanted) = max(exact), min(exact)
    if other == size and limited:
        if margin <= -(size // 2):
            # With half of each size taken off, all are as far below the limit.
            return margin + size // 2, -0.5
        # Margins that get to the limit at the nearest size are below it farther off.
        other, limit = min(limited, key=lambda point: abs(point[0] - size))
        wanted = limit - 1  # Rounding can add as much.
    share = (wanted - margin) / (other - size) if other != size else 0.0
    return margin - round(share * size), share


def _set_margins(item: Any, wanted: _Margins, pcbnew: Any) -> None:
    """Give an item margins of its own where it needs them."""
    current = _margins(item, pcbnew)
    masks = [layer for layer in (pcbnew.F_Mask, pcbnew.B_Mask) if layer in wanted]
    if any(current[layer] != wanted[layer] for layer in masks):
        # The sides can differ by KiCad's own limit on a negative margin, which
        # goes by the size the pad has on each. It limits the lower one again.
        # A via heeds this only where KiCad takes it for a track.
        item.SetLocalSolderMaskMargin(min(wanted[layer][1] for layer in masks))
    pastes = {pcbnew.F_Paste: pcbnew.F_Cu, pcbnew.B_Paste: pcbnew.B_Cu}
    pastes = {layer: copper for layer, copper in pastes.items() if layer in wanted}
    if any(current[layer] != wanted[layer] for layer in pastes):
        # A pad's paste margin is a length and a share of its size, on both sides.
        exact, limited = set(), set()
        for layer, copper in pastes.items():
            size = item.GetSize(copper)
            custom = item.GetShape(copper) == pcbnew.PAD_SHAPE_CUSTOM
            for length, margin in zip((size.x, size.y), wanted[layer]):
                # KiCad takes off no more than half of a size, except a custom pad's.
                at_limit = not custom and margin <= -(length // 2)
                (limited if at_limit else exact).add((length, margin))
        margin, share = _paste_rule(exact, limited)
        item.SetLocalSolderPasteMarginRatio(share)
        item.SetLocalSolderPasteMargin(margin)


def _check_margins(item: Any, wanted: _Margins, pcbnew: Any) -> None:
    """Refuse an item KiCad's bindings cannot give the margins it needs."""
    given = _margins(item, pcbnew)
    # Rounding can put a paste margin off by KiCad's smallest unit, 1 nm.
    if all(
        abs(got - want) <= 1
        for layer, pair in wanted.items()
        for got, want in zip(given[layer], pair)
    ):
        return
    if isinstance(item, pcbnew.PCB_VIA):
        raise Unsupported(
            "The custom rules give the board's vias different solder mask "
            "margins. KiCad cannot plot that for a design variant. Give all "
            "vias without tenting the same margin."
        )
    number = str(item.GetNumber())
    pad = f"pad {number}" if number else "a pad"
    raise Unsupported(
        f"The custom rules give the front and the back of {pad} of "
        f"{item.GetParentFootprint().GetReference()} different solder mask or paste "
        "margins. KiCad cannot plot that for a design variant. Give both sides the "
        "same margins, or set the pad's own in its properties."
    )


def _give_margins(
    clone: Any, margins: dict[tuple[Any, ...], list[_Margins]], pcbnew: Any
) -> None:
    """Give a copy's items the margins read from those they were copied from."""
    copies: dict[tuple[Any, ...], list[Any]] = {}
    for key, item in _items_with_margins(clone, pcbnew):
        copies.setdefault(key, []).append(item)
    if any(key not in margins for key in copies):
        raise BackendError("KiCad's copy of the board does not match it")
    vias = [
        of_via[pcbnew.F_Mask][0]
        for key, items in copies.items()
        if isinstance(items[0], pcbnew.PCB_VIA)
        for of_via in margins[key]
    ]
    if vias:
        # A via's margin is the board's, a negative one as far as its size allows.
        clone.GetDesignSettings().m_SolderMaskExpansion = min(vias)
    for key, items in copies.items():
        wanted = _in_order(margins[key])
        if _in_order(_margins(item, pcbnew) for item in items) == wanted:
            continue
        if wanted[0] != wanted[-1]:
            raise BackendError(
                "The custom rules give items of the board that share a UUID "
                "different solder mask or paste margins, so a copy's cannot be told "
                "apart. Save the board and open it again: KiCad then gives each a "
                "UUID of its own."
            )
        for item in items:
            _set_margins(item, margins[key][0], pcbnew)
            _check_margins(item, margins[key][0], pcbnew)


def _give_net_classes(clone: Any, source: Any) -> None:
    """Put the nets of a copy in the net classes they have on its source.

    A copy does not get the project's classes, so a text that names the class of
    a pad's net would say Default. Each class is a shared pointer, which the copy
    can keep once the source is gone.
    """
    for net in source.GetNetsByName().values():
        name, net_class = str(net.GetNetname()), net.GetNetClassSlow()
        copied = clone.FindNet(name) if name else None
        if copied is not None:
            copied.SetNetClass(net_class)


def _dimensions(
    board: Any, pcbnew: Any
) -> Iterator[tuple[tuple[Any, ...], Any, _Drawn]]:
    """Yield a key to each dimension, the dimension, and how it is drawn now.

    A copy's dimension has the key of the one it was copied from.
    """

    def found(container: Any) -> Iterator[tuple[tuple[Any, ...], Any, _Drawn]]:
        for item in _uncast_items(container, _read_copy):
            if not str(item.GetClass()).startswith("PCB_DIM_"):
                continue
            dimension = item.Cast()
            key = (_uuid(dimension, _read_copy), *_xy(dimension.GetStart(), _read_copy))
            lines = pcbnew.SHAPE_POLY_SET()
            dimension.TransformShapeToPolygon(
                lines, dimension.GetLayer(), 0, _DRAWN_ERROR_NM, pcbnew.ERROR_INSIDE
            )
            units, text = dimension.GetUnits(), dimension.GetShownText(True)
            yield key, dimension, (int(units), str(text), str(lines.Format(False)))

    yield from found(board.Drawings())
    for part in _uncast_items(board.Footprints(), _read_copy):
        yield from found(part.GraphicalItems())


def _drawn_dimensions(
    board: Any, content: str, pcbnew: Any
) -> dict[tuple[Any, ...], _Drawn]:
    """Read how the dimensions of the open board are drawn, by their keys."""
    if "(dimension" not in content:  # Few boards have any, and looking takes time.
        return {}
    return {key: drawn for key, _item, drawn in _dimensions(board, pcbnew)}


def _draw_dimensions(
    clone: Any, drawn: dict[tuple[Any, ...], _Drawn], pcbnew: Any
) -> None:
    """Draw a copy's dimensions as those they were copied from.

    KiCad works out a dimension's text and lines as it reads or changes it.
    Those in the units of their board are in millimetres on a copy, and its
    lines can leave the wrong gap for a text with variables, whose values it got
    later or that differ in its variant. So KiCad must still have the project.
    """
    if not drawn:
        return
    for key, dimension, as_read in _dimensions(clone, pcbnew):
        if key not in drawn:
            raise BackendError("KiCad's copy of the board does not match it")
        if as_read != drawn[key]:
            dimension.SetUnits(drawn[key][0])
            dimension.Update()


def _copy_board(
    source: Any, content: str, pcbnew: Any, variant: str, guard: Callable[[], None]
) -> Any:
    """Parse a board's content into a copy of it switched to ``variant``.

    ``guard`` runs before each step that reads the source, and before the copy
    is given its project.
    """
    clone = parse_board(content, "copy of the board", pcbnew)
    try:
        clone.SetCurrentVariant(variant)
        if str(clone.GetCurrentVariant()) != variant:
            raise BackendError(f"KiCad could not select design variant {variant!r}")
        # Opening a board works out what its copper joins; parsing one does not.
        # KiCad goes by that to plot the land of a via or pad that drops its
        # unused ones, and would leave out each land only a track joins.
        if not clone.BuildConnectivity():
            raise BackendError("KiCad could not work out what the copy's copper joins")
        guard()
        clone.SetFileName(source.GetFileName())
        guard()
        _give_net_classes(clone, source)
        guard()
        project = source.GetProject()
        guard()
        if project is not None:
            # Reference-only attachment preserves native variant/project text
            # without replacing shared project settings. Never reattach.
            clone.SetProject(project, True)
        return clone
    except BaseException:
        release(clone)
        raise


def _still_open(
    open_board: Callable[[], Any], identity: str, guard: Callable[[], None] = unguarded
) -> Any:
    """Return the open board; raise BoardChanged if it is not the one identified."""
    guard()
    board = open_board()
    if board_identity(board, guard) != identity:
        raise BoardChanged(BOARD_REPLACED)
    return board


def open_board_plotter(
    open_board: Callable[[], Any], pcbnew: Any, theme: str, guard: Callable[[], None]
) -> SwigLayerPlotter:
    """Plot the open board as the editor shows it, from a copy the plotter releases.

    The copy lacks the project's custom rules, so its solder mask and paste
    layers can differ from what fabrication gets.
    """
    copy = None
    try:
        with guarded(guard) as check:
            source = open_board()
            identity = board_identity(source, check)
            check()
            variant = str(source.GetCurrentVariant())
            content = _ordered_content(source, pcbnew, variant)
            drawn = _drawn_dimensions(source, content, pcbnew)
            copy = _copy_board(source, content, pcbnew, variant, check)
            _still_open(open_board, identity, check)
            _draw_dimensions(copy, drawn, pcbnew)
            for collection in _PLOTTED_ITEMS:
                count = len(collection_items(source, collection))
                if len(collection_items(copy, collection)) != count:
                    raise BackendError(
                        "KiCad's copy of the board lacks some of its items"
                    )
        return SwigLayerPlotter(
            copy,
            pcbnew,
            theme,
            lambda: _still_open(open_board, identity),
            lambda: release(copy),
        )
    except BaseException:
        if copy is not None:
            release(copy)
        raise


class SwigBoardView:
    """The open board as it was when the view was made, showing one design variant.

    The copy borrows the open board's project, which KiCad frees with that
    board. So plotting, reading its copper and the two checks refuse once the
    editor has another board or none, and so does making the view.

    ``guard`` runs before the open board is read, between the steps of that,
    and after the last.
    """

    def __init__(
        self,
        open_board: Callable[[], Any],
        pcbnew: Any,
        variant: str,
        guard: Callable[[], None],
    ) -> None:
        self.variant = variant
        self._open_board = open_board
        self._pcbnew = pcbnew
        clone = None
        try:
            with guarded(guard) as check:
                source = open_board()
                self._source_identity = board_identity(source, check)
                content = _board_content(source, pcbnew, check)
                self._source_digest = _digest(content)
                margins = _board_margins(source, pcbnew, check)
                check()
                drawn = _drawn_dimensions(source, content, pcbnew)
                outdated = refill_marked(source)
                clone = _copy_board(source, content, pcbnew, variant, check)
                self._source(check)
                self._shown_variables = _text_variables(clone)
                _give_margins(clone, margins, pcbnew)
                _draw_dimensions(clone, drawn, pcbnew)
                # KiCad saves no such mark, and no UUID of a teardrop to tell which
                # zone had one. Any of them makes the copper unfit for a review.
                if outdated:
                    mark_refill(clone)
        except BaseException:
            if clone is not None:
                release(clone)
            raise
        self._clone: Optional[Any] = clone

    def _copy(self) -> Any:
        """Return KiCad's copy; raise RuntimeError once the view is closed."""
        if self._clone is None:
            raise RuntimeError("The board view is closed.")
        return self._clone

    @property
    def closed(self) -> bool:
        """Whether the copy has been released."""
        return self._clone is None

    def close(self) -> None:
        """Release the copy; closing again does nothing."""
        clone, self._clone = self._clone, None
        if clone is not None:
            release(clone)

    def layers(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardLayers:
        """Read which layers the copy has, which are the open board's."""
        with guarded(guard) as check:
            return read_layers(self._copy(), check)

    def copper_facts(
        self,
        unplotted_layers: frozenset[str],
        wants_outline: Callable[[CopperTrack, Sequence[CopperLand]], bool],
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> CopperFacts:
        """Read the copy's copper, with the net classes of the open board."""
        with guarded(guard) as check:
            # The copy can hold KiCad's default net settings after it is given
            # its project. Only these come from the open board, so they are read
            # first, while the board is known to be there.
            net_classes = read_net_classes(self._source(check), check)
            return read_copper_facts(
                self._copy(),
                net_classes,
                self._pcbnew,
                unplotted_layers,
                wants_outline,
                check,
            )

    def zones_filled(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> bool:
        """Read whether the copper the view shows was up to date when it was copied."""
        with guarded(guard) as check:
            self._source(check)
            return zones_filled(self._copy())

    def layer_plotter(
        self,
        theme: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> SwigLayerPlotter:
        """Plot the copy for images, as the variant shows it."""

        def check() -> None:
            """Refuse once the view is closed, or without the board it copied."""
            self._source()
            self._copy()

        with guarded(guard) as asked:
            self._source(asked)
            return SwigLayerPlotter(self._copy(), self._pcbnew, theme, check)

    def export_gerbers(self, directory: str, job: GerberJob) -> None:
        """Plot layers of the copy, with the variant's text and parts."""
        self._source()
        export_gerbers(self._copy(), self._pcbnew, directory, job)

    def export_drill(self, directory: str) -> None:
        """Write the copy's drill files and their maps."""
        self._source()
        export_drill(self._copy(), self._pcbnew, directory)

    def _source(self, guard: Callable[[], None] = unguarded) -> Any:
        """Return the board the view copied; raise BoardChanged if it is not open."""
        return _still_open(self._open_board, self._source_identity, guard)

    def board_changed(self) -> bool:
        """Return whether the board has been edited since the view copied it."""
        content = _board_content(self._source(), self._pcbnew)
        return _digest(content) != self._source_digest

    def text_variables_changed(self) -> bool:
        """Return whether the project's text variables differ from those the view shows."""
        self._source()
        return _text_variables(self._copy()) != self._shown_variables
