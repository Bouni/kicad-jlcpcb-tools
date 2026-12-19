"""How every backend writes an edit batch: all of it, or none of it."""

from collections.abc import Callable, Sequence
from functools import partial
import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from .support import Board, PadSpec, Part, RecordSpec, Variants
from .swig_board import kicad_editor

MakeBoard = Callable[[Sequence[Part]], Board]


def _fields(component: Any) -> list[tuple[str, str, bool]]:
    """Return a component's Default fields as (name, text, visible), in order."""
    return [
        (field.name, field.text, field.visible)
        for field in component.default.fields.values()
    ]


def _copies(component: Any, name: str) -> list[tuple[str, bool]]:
    """Return (text, visible) of every Default field with this name, in order."""
    state = component.default
    return [
        (record.text, record.visible)
        for record in (*state.replaced_fields, state.fields[name])
        if record.name == name
    ]


def _edit(
    api: SimpleNamespace, component: Any, **operations: Any
) -> Any:  # a ComponentEdit
    """Edit a footprint's own fields and flags, from the state just read."""
    return api.default_edit(component, **operations)


def test_field_edits_read_back(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Set, add, hide and show fields; a new field goes last, the others stay.

    A KiCad that shows no field but Reference and Value is not asked to
    show one, and one that sorts its fields by name holds the new one in
    its place.
    """
    api = backend_modules.api
    made = board(
        [Part("R1", fields=(("LCSC", "C1"), ("MPN", "RC0603"), ("Note", "x")))]
    )
    backend = made.backend
    (r1,) = backend.snapshot().components
    shown = made.shows_fields

    after = backend.apply(
        "edit fields",
        [
            _edit(
                api,
                r1,
                set_fields=(("LCSC", "C25804"), ("JLC", "C2")),
                field_visibility=(
                    ("LCSC", False),
                    ("JLC", False),
                    *((("MPN", True),) if shown else ()),
                ),
            )
        ],
    )

    own = [
        ("LCSC", "C25804", False),
        ("MPN", "RC0603", shown),
        ("Note", "x", shown),
        ("JLC", "C2", False),
    ]
    assert _fields(after.get(r1.key)) == [
        ("Reference", "R1", True),
        ("Value", "10k", True),
        *((name, "", False) for name in made.builtin_fields[2:]),
        *(sorted(own) if made.sorts_fields else own),
    ]
    assert after == backend.snapshot()


def test_setting_reference_renames_the_footprint(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """The footprint is found by its new reference, and no longer by its old one.

    KiCad 7 keeps Reference apart from its fields and refuses the edit.
    """
    api = backend_modules.api
    made = board([Part("R1", fields=(("LCSC", "C1"),)), Part("R2")])
    backend = made.backend
    before = backend.snapshot()
    (r1,) = before.by_reference("R1")
    rename = [_edit(api, r1, set_fields=(("Reference", "R9"),))]

    if made.edits_reference:
        after = backend.apply("rename", rename)
        assert [c.key for c in after.by_reference("R9")] == [r1.key]
        assert after.by_reference("R1") == ()
        assert after.get(r1.key).default.fields["Reference"].text == "R9"
        assert after == backend.snapshot()
    else:
        with pytest.raises(api.EditRejected):
            backend.apply("rename", rename)
        assert backend.snapshot() == before


def test_a_field_is_shown_only_where_kicad_can_show_one(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Showing a hidden field reads back shown; where KiCad shows none, it is refused."""
    api = backend_modules.api
    made = board([Part("R1", fields=(("LCSC", "C1"),), hidden=("LCSC",))])
    backend = made.backend
    before = backend.snapshot()
    (r1,) = before.components
    show = [_edit(api, r1, field_visibility=(("LCSC", True),))]

    if made.shows_fields:
        after = backend.apply("show", show)
        assert after.get(r1.key).default.fields["LCSC"].visible
    else:
        with pytest.raises(api.EditRejected):
            backend.apply("show", show)
        assert backend.snapshot() == before


def test_flag_edits_read_back_independently(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Each flag changes alone; the others and the fields stay as they were."""
    api = backend_modules.api
    backend = board([Part("R1"), Part("R2"), Part("R3", exclude_from_bom=True)]).backend
    r1, r2, r3 = backend.snapshot().components

    after = backend.apply(
        "edit flags",
        [
            _edit(api, r1, flags=(("exclude_from_bom", True),)),
            _edit(api, r2, flags=(("exclude_from_pos", True),)),
            _edit(api, r3, flags=(("exclude_from_bom", False),)),
        ],
    )

    assert [
        (state.dnp, state.exclude_from_bom, state.exclude_from_pos)
        for state in (component.default for component in after.components)
    ] == [(False, True, False), (False, False, True), (False, False, False)]
    assert [_fields(component) for component in after.components] == [
        _fields(component) for component in (r1, r2, r3)
    ]


def test_edits_needed_tells_a_change_from_a_no_op_without_writing(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Setting what a footprint already holds is no change; nothing is written."""
    api = backend_modules.api
    backend = board([Part("R1", fields=(("LCSC", "C1"),))]).backend
    before = backend.snapshot()
    (r1,) = before.components

    assert not backend.edits_needed([])
    assert not backend.edits_needed(
        [
            _edit(
                api,
                r1,
                set_fields=(("LCSC", "C1"),),
                flags=(("exclude_from_pos", False),),
            )
        ]
    )
    assert backend.edits_needed([_edit(api, r1, set_fields=(("LCSC", "C2"),))])
    assert backend.edits_needed([_edit(api, r1, set_fields=(("JLC", ""),))])
    assert backend.snapshot() == before


def test_a_stale_revision_writes_nothing(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """An edit made from an old state stops the whole batch before any write."""
    api = backend_modules.api
    backend = board([Part("R1"), Part("R2")]).backend
    r1, r2 = backend.snapshot().components
    backend.apply("first", [_edit(api, r2, set_fields=(("LCSC", "C2"),))])
    before = backend.snapshot()
    stale = [
        _edit(api, r1, set_fields=(("LCSC", "C1"),)),
        _edit(api, r2, set_fields=(("LCSC", "C3"),)),
    ]

    with pytest.raises(api.StaleTarget):
        backend.edits_needed(stale)
    with pytest.raises(api.StaleTarget):
        backend.apply("second", stale)
    assert backend.snapshot() == before


def test_a_batch_check_sees_the_board_and_its_refusal_writes_nothing(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """The caller's check is shown the board before the first write; a refusal stops it."""
    api = backend_modules.api
    backend = board([Part("R1"), Part("R2")]).backend
    before = backend.snapshot()
    r1, r2 = before.components
    seen = []

    def check(snapshot: Any) -> None:
        seen.append(snapshot)
        raise api.StaleTarget("refused")

    batch = [
        _edit(api, r1, set_fields=(("LCSC", "C1"),)),
        _edit(api, r2, set_fields=(("LCSC", "C2"),)),
    ]
    with pytest.raises(api.StaleTarget, match="refused"):
        backend.apply("checked", batch, check=check)
    assert seen == [before]
    assert backend.snapshot() == before
    assert not backend.lock.tripped
    backend.apply("checked", batch, check=seen.append)
    assert [c.default.fields["LCSC"].text for c in backend.snapshot().components] == [
        "C1",
        "C2",
    ]


@pytest.mark.parametrize(
    "problem",
    ["twice", "flag", "drop a field of its own", "hide a missing field"],
)
def test_an_invalid_batch_writes_nothing(
    board: MakeBoard, backend_modules: SimpleNamespace, problem: str
) -> None:
    """A batch no backend may write is rejected whole, before anything changes."""
    api = backend_modules.api
    backend = board([Part("R1"), Part("R2")]).backend
    before = backend.snapshot()
    r1, r2 = before.components
    valid = _edit(api, r1, set_fields=(("LCSC", "C1"),))
    invalid = {
        "twice": _edit(api, r1, flags=(("exclude_from_bom", True),)),
        "flag": _edit(api, r2, flags=(("hidden", True),)),
        "drop a field of its own": _edit(api, r2, use_base=("LCSC",)),
        "hide a missing field": _edit(api, r2, field_visibility=(("LCSC", False),)),
    }[problem]

    with pytest.raises(api.EditRejected):
        backend.edits_needed([valid, invalid])
    with pytest.raises(api.EditRejected):
        backend.apply("invalid", [valid, invalid])
    assert backend.snapshot() == before


def test_a_failed_write_is_undone(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """When a later write fails, the earlier ones are put back and editing goes on."""
    api = backend_modules.api
    made = board([Part("R1", fields=(("LCSC", "C1"),)), Part("R2")])
    backend = made.backend
    before = backend.snapshot()
    r1, r2 = before.components
    made.fail_writes("R2")
    batch = [
        _edit(
            api, r1, set_fields=(("LCSC", "C9"),), flags=(("exclude_from_pos", True),)
        ),
        _edit(
            api, r2, set_fields=(("LCSC", "C9"),), field_visibility=(("LCSC", False),)
        ),
    ]

    with pytest.raises(api.EditRejected, match="^Writing R2 failed: .*put back"):
        backend.apply("assign", batch)
    assert backend.snapshot() == before
    after = backend.apply("assign", batch[:1])
    assert after.get(r1.key).default.fields["LCSC"].text == "C9"


def test_a_write_that_cannot_be_undone_stops_further_edits(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Once a failed write could not be put back, the backend refuses every edit.

    It trips the board's lock, and every later edit is refused with the
    lock's reason, the recovery failure's own words.
    """
    api = backend_modules.api
    made = board([Part("R1"), Part("R2")])
    backend = made.backend
    r1, r2 = backend.snapshot().components
    made.fail_writes("R2", False)

    with pytest.raises(api.EditRecoveryFailed):
        backend.apply(
            "assign",
            [
                _edit(api, r1, set_fields=(("LCSC", "C1"),)),
                _edit(api, r2, set_fields=(("LCSC", "C2"),)),
            ],
        )
    assert backend.lock.reason == api.EDIT_RECOVERY_FAILED
    current = backend.snapshot().get(r1.key)
    assert current.default.fields.get("LCSC") is None
    with pytest.raises(api.BoardChanged, match="recovery failed"):
        backend.edits_needed([_edit(api, current, flags=(("exclude_from_bom", True),))])
    with pytest.raises(api.BoardChanged, match="recovery failed"):
        backend.apply(
            "again", [_edit(api, current, flags=(("exclude_from_bom", True),))]
        )


def test_a_refused_board_is_refused_before_its_batch_is_checked(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Once the board's lock is tripped, any batch gets the lock's reason.

    That includes a batch no backend may write.
    """
    api = backend_modules.api
    backend = board([Part("R1")]).backend
    (r1,) = backend.snapshot().components
    twice = [
        _edit(api, r1, set_fields=(("LCSC", "C1"),)),
        _edit(api, r1, flags=(("exclude_from_bom", True),)),
    ]
    backend.lock.trip(api.BOARD_UNREAD)

    for call in (backend.edits_needed, partial(backend.apply, "assign")):
        with pytest.raises(api.BoardChanged) as raised:
            call(twice)
        assert str(raised.value) == api.BOARD_UNREAD


@pytest.mark.parametrize("method", ["edits_needed", "apply"])
def test_an_edit_that_finds_the_board_closed_trips_the_lock(
    board: MakeBoard, backend_modules: SimpleNamespace, method: str
) -> None:
    """An edit refused for want of the board keeps refusing, with that reason."""
    api = backend_modules.api
    made = board([Part("R1")])
    backend = made.backend
    (r1,) = backend.snapshot().components
    batch = [_edit(api, r1, set_fields=(("LCSC", "C1"),))]
    made.close()
    call = {
        "edits_needed": backend.edits_needed,
        "apply": partial(backend.apply, "assign"),
    }[method]

    with pytest.raises(api.BoardChanged) as raised:
        call(batch)
    assert backend.lock.reason == str(raised.value)


def test_a_footprint_gone_from_the_board_is_stale(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """An edit to a footprint the board no longer has writes nothing."""
    api = backend_modules.api
    backend = board([Part("R1")]).backend
    before = backend.snapshot()
    gone = api.ComponentEdit(
        "not-on-this-board", "revision", flags=(("exclude_from_bom", True),)
    )

    with pytest.raises(api.StaleTarget):
        backend.apply("edit", [gone])
    assert backend.snapshot() == before


def test_no_edit_is_written_to_footprints_sharing_a_uuid(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Footprints sharing a UUID are read apart by key, but neither is edited.

    Their keys follow their places on the board, so nothing tells an edit's
    target from the other for certain. A batch with an edit to either
    writes nothing, not even its other edits.
    """
    api = backend_modules.api
    backend = board(
        [
            Part("R1", fields=(("LCSC", "C1"),)),
            Part("R2", fields=(("LCSC", "C2"),), uuid_of="R1"),
            Part("R3"),
        ]
    ).backend
    before = backend.snapshot()
    shared = [c for c in before.components if c.reference != "R3"]
    (other,) = before.by_reference("R3")
    assert [c.key for c in shared] == [shared[0].uuid, f"{shared[0].uuid}#2"]

    for component in shared:
        batch = [
            _edit(api, other, set_fields=(("LCSC", "C3"),)),
            _edit(api, component, set_fields=(("LCSC", "C9"),)),
        ]
        with pytest.raises(api.EditRejected):
            backend.edits_needed(batch)
        with pytest.raises(api.EditRejected):
            backend.apply("assign", batch)
    assert backend.snapshot() == before


@pytest.mark.parametrize("package", ["Lib:R_1206", "Lib:R_0603"])
def test_an_edit_is_stale_once_a_footprint_sharing_its_uuid_is_deleted(
    board: MakeBoard, backend_modules: SimpleNamespace, package: str
) -> None:
    """Deleting the first of two footprints sharing a UUID gives its key to the second.

    An edit made for either before then writes nothing, whether the two
    have one package or two; one made after reading the board again works.
    """
    api = backend_modules.api
    made = board(
        [
            Part("R1", footprint="Lib:R_0603", fields=(("LCSC", "C1"),)),
            Part("R1", footprint=package, fields=(("LCSC", "C1"),), uuid_of="R1"),
        ]
    )
    backend = made.backend
    first, second = backend.snapshot().components
    edits = [_edit(api, c, set_fields=(("LCSC", "C9"),)) for c in (first, second)]
    made.delete(first.key)
    before = backend.snapshot()

    for edit in edits:
        with pytest.raises(api.StaleTarget):
            backend.apply("assign", [edit])
    assert backend.snapshot() == before
    (survivor,) = before.components
    after = backend.apply(
        "assign", [_edit(api, survivor, set_fields=edits[0].set_fields)]
    )
    assert after.get(survivor.key).default.fields["LCSC"].text == "C9"


@pytest.mark.parametrize("difference", ["package", "pads", "nothing"])
def test_no_edit_is_written_once_footprints_sharing_a_uuid_change_places(
    board: MakeBoard, backend_modules: SimpleNamespace, difference: str
) -> None:
    """Putting the second of two footprints sharing a UUID first swaps their keys.

    An edit made for either before then writes nothing, whether the two
    differ in package, in pads, or in nothing a backend reads.
    """
    api = backend_modules.api
    smd = (PadSpec("1", "smd"), PadSpec("2", "smd"))
    pth = (PadSpec("1", "pth"), PadSpec("2", "pth"))
    package, pads = {
        "package": ("Lib:R_1206", smd),
        "pads": ("Lib:R_0603", pth),
        "nothing": ("Lib:R_0603", smd),
    }[difference]
    made = board(
        [
            Part("R1", footprint="Lib:R_0603", fields=(("LCSC", "C1"),), pads=smd),
            Part(
                "R1",
                footprint=package,
                fields=(("LCSC", "C1"),),
                pads=pads,
                uuid_of="R1",
            ),
        ]
    )
    backend = made.backend
    first, second = backend.snapshot().components
    edits = [_edit(api, c, set_fields=(("LCSC", "C9"),)) for c in (first, second)]
    made.move_first(second.key)
    before = backend.snapshot()
    assert [(c.footprint_lib_id, c.pads) for c in before.components] == [
        (second.footprint_lib_id, second.pads),
        (first.footprint_lib_id, first.pads),
    ]

    for edit in edits:
        with pytest.raises(api.EditRejected):
            backend.apply("assign", [edit])
    assert backend.snapshot() == before


def test_a_repeated_field_is_written_in_every_copy(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Every field of a repeated name takes the new text and visibility; none goes.

    A KiCad that keeps one text per name holds only the later one.
    """
    api = backend_modules.api
    made = board([Part("R1", fields=(("LCSC", "C1"), ("MPN", "X"), ("LCSC", "C2")))])
    backend = made.backend
    (r1,) = backend.snapshot().components
    kept = made.keeps_repeated_fields
    assert r1.default.duplicate_names == (("LCSC",) if kept else ())

    # The later field already holds C2; the earlier one, where kept, does not.
    assert backend.edits_needed([_edit(api, r1, set_fields=(("LCSC", "C2"),))]) is kept
    after = backend.apply(
        "assign",
        [
            _edit(
                api,
                r1,
                set_fields=(("LCSC", "C25804"),),
                field_visibility=(("LCSC", False),),
            )
        ],
    ).get(r1.key)

    assert _copies(after, "LCSC") == [("C25804", False)] * (2 if kept else 1)
    assert after.default.duplicate_names == (("LCSC",) if kept else ())
    assert after.default.fields["MPN"].text == "X"
    assert not backend.edits_needed(
        [_edit(api, after, set_fields=(("LCSC", "C25804"),))]
    )


def test_a_failed_write_puts_back_every_copy(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Undoing a batch restores each field of a repeated name as it was."""
    api = backend_modules.api
    made = board(
        [Part("R1", fields=(("LCSC", "C1"), ("MPN", "X"), ("LCSC", "C2"))), Part("R2")]
    )
    backend = made.backend
    before = backend.snapshot()
    r1, r2 = before.components
    made.fail_writes("R2")

    with pytest.raises(api.EditRejected):
        backend.apply(
            "assign",
            [
                _edit(
                    api,
                    r1,
                    set_fields=(("LCSC", "C9"),),
                    field_visibility=(("LCSC", False),),
                ),
                _edit(api, r2, set_fields=(("LCSC", "C9"),)),
            ],
        )
    assert backend.snapshot() == before
    shown = made.shows_fields
    assert _copies(backend.snapshot().get(r1.key), "LCSC") == [
        *([("C1", shown)] if made.keeps_repeated_fields else []),
        ("C2", shown),
    ]


class _PcbEditor:
    """KiCad's PCB editor frame: its plugin menu, and RunActionPlugin around Run().

    Sending the plugin's menu command opens KiCad's action wrapper, runs the
    plugin, and closes the wrapper. ``seen`` records the Default fields of
    R1 just before the wrapper opens and just after it closes.
    """

    def __init__(self, editor: Any, backend: Any, dispatcher: Any) -> None:
        self.editor, self.backend, self.dispatcher = editor, backend, dispatcher
        self.seen: list[str] = []
        item = SimpleNamespace(
            GetSubMenu=lambda: None,
            GetItemLabelText=lambda: "JLCPCB Tools",
            GetId=lambda: 71,
        )
        menu = SimpleNamespace(GetMenuItems=lambda: [item])
        self.GetMenuBar = lambda: SimpleNamespace(GetMenus=lambda: [(menu, "Tools")])

    def IsBeingDeleted(self) -> bool:
        return False

    def IsEnabled(self) -> bool:
        return True

    def GetEventHandler(self) -> "_PcbEditor":
        return self

    def _lcsc(self) -> str:
        field = self.backend.snapshot().by_reference("R1")[0].default.fields.get("LCSC")
        return field.text if field is not None else ""

    def ProcessEvent(self, _event: Any) -> bool:
        self.seen.append(self._lcsc())
        self.editor.running = True
        try:
            assert self.dispatcher.run_pending()
        finally:
            self.editor.running = False
        self.seen.append(self._lcsc())
        return True


@pytest.mark.native_kicad
@pytest.mark.skipif(
    'os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1"',
    reason="Native KiCad tests require an explicit opt-in",
)
def test_swig_writes_run_inside_kicads_action_wrapper(
    request: pytest.FixtureRequest, backend_modules: SimpleNamespace
) -> None:
    """The write happens while KiCad's wrapper is open, never before it.

    That wrapper is what gives the user one undo step and the modified flag;
    SWIG exposes no undo stack to check directly.
    """
    api, swig = backend_modules.api, backend_modules.swig
    commit = importlib.import_module(f"{swig.__name__}.commit")
    editor = kicad_editor(backend_modules, [Part("R1")], request)
    dispatcher = commit.ActionDispatcher(editor, "JLCPCB Tools")
    frame = _PcbEditor(editor, None, dispatcher)
    backend = swig.SwigBackend(
        editor, commit=partial(dispatcher.run, context=(frame, dispatcher.board_id()))
    )
    frame.backend = backend
    (r1,) = backend.snapshot().components

    after = backend.apply("assign", [_edit(api, r1, set_fields=(("LCSC", "C25804"),))])

    assert frame.seen == ["", "C25804"]
    assert after.get(r1.uuid).default.fields["LCSC"].text == "C25804"
    assert not editor.IsActionRunning()


VARIANTS = Variants((("A", "Fitted"), ("B", "Cheaper")))


def test_dnp_edits_read_back(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """DNP is set and cleared as the exclusions are, and the other flags stay.

    A KiCad with no DNP flag refuses the batch whole.
    """
    api = backend_modules.api
    made = board([Part("R1"), Part("R2", dnp=True, exclude_from_bom=True)])
    backend = made.backend
    before = backend.snapshot()
    r1, r2 = before.components
    batch = [
        _edit(api, r1, flags=(("dnp", True),)),
        _edit(api, r2, flags=(("dnp", False),)),
    ]

    if not made.holds_dnp:
        with pytest.raises(api.EditRejected):
            backend.apply("fit", batch)
        assert backend.snapshot() == before
        return
    after = backend.apply("fit", batch)
    assert [
        (state.dnp, state.exclude_from_bom, state.exclude_from_pos)
        for state in (component.default for component in after.components)
    ] == [(True, False, False), (False, True, False)]


def test_variant_edits_read_back(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """A variant's own text is set and dropped, and its flags set, in its record.

    A variant with no record yet gets one holding only what the edit sets,
    with the flags it showed. A field the footprint lacks can be the
    variant's own. The footprint's own state, and its other variants, stay.
    """
    api = backend_modules.api
    made = variant_board(
        [
            Part(
                "R1",
                fields=(("LCSC", "C1"),),
                records=(RecordSpec("A", (("LCSC", "C2"),), exclude_from_pos=True),),
            ),
            Part("R2", exclude_from_bom=True),
        ],
        VARIANTS,
    )
    backend = made.backend
    before = backend.snapshot()
    r1, r2 = before.components

    after = backend.apply(
        "edit variants",
        [
            api.variant_edit(r1, "A", use_base=("LCSC",), set_fields=(("MPN", "X1"),)),
            api.variant_edit(
                r1, "B", set_fields=(("LCSC", "C3"),), flags=(("dnp", True),)
            ),
            api.variant_edit(r2, "A", flags=(("exclude_from_pos", True),)),
        ],
    )

    one, two = after.get(r1.key), after.get(r2.key)
    assert (
        one.states["A"].fields["LCSC"].text,
        one.states["A"].fields["MPN"].text,
        one.states["A"].overridden,
        one.states["A"].exclude_from_pos,
    ) == ("C1", "X1", frozenset({"MPN"}), True)
    assert (
        one.states["B"].fields["LCSC"].text,
        one.states["B"].overridden,
        one.states["B"].dnp,
    ) == ("C3", frozenset({"LCSC"}), True)
    assert (
        two.states["A"].dnp,
        two.states["A"].exclude_from_bom,
        two.states["A"].exclude_from_pos,
        two.states["A"].overridden,
    ) == (False, True, True, frozenset())
    assert [c.default for c in after.components] == [
        c.default for c in before.components
    ]
    assert two.states["B"] == before.get(r2.key).states["B"]


def test_a_variant_edit_that_changes_nothing_writes_nothing(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """A record left as it is, or text dropped that a variant does not hold, is no change.

    Setting a field or a flag gives a variant a record, even with what it
    already shows: from then on the variant keeps that when the footprint's
    own changes, so its revision changes with the record.
    """
    api = backend_modules.api
    made = variant_board(
        [
            Part(
                "R1",
                fields=(("LCSC", "C1"),),
                records=(RecordSpec("A", exclude_from_pos=True),),
            )
        ],
        VARIANTS,
    )
    backend = made.backend
    before = backend.snapshot()
    (r1,) = before.components

    unchanged = [
        api.variant_edit(r1, "A", flags=(("exclude_from_pos", True),)),
        api.variant_edit(r1, "B", use_base=("LCSC",)),
    ]
    assert not backend.edits_needed(unchanged)
    assert backend.apply("nothing", unchanged) == before
    for operations in (
        {"set_fields": (("LCSC", "C1"),)},
        {"flags": (("dnp", False),)},
    ):
        assert backend.edits_needed([api.variant_edit(r1, "B", **operations)])

    after = backend.apply("pin", [api.variant_edit(r1, "B", flags=(("dnp", False),))])
    pinned, following = after.get(r1.key), before.get(r1.key)
    assert pinned.states["B"].own_record and not following.states["B"].own_record
    assert pinned.states["B"].fields == following.states["B"].fields
    assert not pinned.states["B"].dnp
    assert pinned.variant_revision("B") != following.variant_revision("B")
    (r1,) = backend.apply(
        "fit", [api.default_edit(after.get(r1.key), flags=(("dnp", True),))]
    ).components
    assert (r1.default.dnp, r1.states["A"].dnp, r1.states["B"].dnp) == (
        True,
        False,
        False,
    )


def test_a_footprint_and_its_variant_edited_in_one_batch(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """A variant shows the footprint's new text wherever it has none of its own."""
    api = backend_modules.api
    made = variant_board([Part("R1", fields=(("LCSC", "C1"),))], VARIANTS)
    backend = made.backend
    (r1,) = backend.snapshot().components

    after = backend.apply(
        "assign",
        [
            _edit(api, r1, set_fields=(("LCSC", "C7"),)),
            api.variant_edit(r1, "A", flags=(("dnp", True),)),
        ],
    )

    component = after.get(r1.key)
    assert component.default.fields["LCSC"].text == "C7"
    assert (component.states["A"].fields["LCSC"].text, component.states["A"].dnp) == (
        "C7",
        True,
    )


@pytest.mark.parametrize("flag", ["dnp", "exclude_from_bom", "exclude_from_pos"])
def test_a_new_variant_record_takes_the_flags_the_batch_gives_its_footprint(
    variant_board: MakeBoard, backend_modules: SimpleNamespace, flag: str
) -> None:
    """A variant that showed the footprint's flags still shows them as the batch leaves them.

    The variant's edit asks only for text, so its new record must not hold
    the flag the footprint had before the batch.
    """
    api = backend_modules.api
    made = variant_board([Part("R1", fields=(("LCSC", "C1"),))], VARIANTS)
    backend = made.backend
    (r1,) = backend.snapshot().components

    after = backend.apply(
        "assign",
        [
            _edit(api, r1, flags=((flag, True),)),
            api.variant_edit(r1, "A", set_fields=(("LCSC", "C9"),)),
        ],
    )

    component = after.get(r1.key)
    assert getattr(component.default, flag)
    assert component.states["A"].fields["LCSC"].text == "C9"
    assert getattr(component.states["A"], flag)
    assert getattr(component.states["B"], flag)


def test_a_variant_edit_goes_stale_with_its_footprint_or_its_variant(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """A change to the footprint or to that variant stops the edit; another variant's does not."""
    api = backend_modules.api
    made = variant_board([Part("R1", fields=(("LCSC", "C1"),))], VARIANTS)
    backend = made.backend
    (r1,) = backend.snapshot().components
    in_a = api.variant_edit(r1, "A", set_fields=(("LCSC", "C5"),))

    (r1,) = backend.apply(
        "B", [api.variant_edit(r1, "B", set_fields=(("LCSC", "C6"),))]
    ).components
    assert backend.edits_needed([in_a])

    backend.apply("A", [api.variant_edit(r1, "A", flags=(("dnp", True),))])
    with pytest.raises(api.StaleTarget):
        backend.apply("late", [in_a])

    (r1,) = backend.snapshot().components
    in_a = api.variant_edit(r1, "A", set_fields=(("LCSC", "C5"),))
    backend.apply("own", [_edit(api, r1, set_fields=(("LCSC", "C2"),))])
    before = backend.snapshot()
    with pytest.raises(api.StaleTarget):
        backend.apply("late", [in_a])
    assert backend.snapshot() == before


def test_an_edit_for_a_variant_the_board_lacks_writes_nothing(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """A variant no longer on the board is stale; a KiCad with none refuses the edit."""
    api = backend_modules.api
    made = board([Part("R1"), Part("R2")], VARIANTS)
    backend = made.backend
    before = backend.snapshot()
    r1, r2 = before.components
    batch = [
        _edit(api, r1, set_fields=(("LCSC", "C1"),)),
        api.ComponentEdit(
            r2.key, r2.revision, variant="Gone", set_fields=(("LCSC", "C2"),)
        ),
    ]

    expected = api.StaleTarget if made.holds_variants else api.EditRejected
    with pytest.raises(expected):
        backend.apply("assign", batch)
    assert backend.snapshot() == before


def test_a_failed_variant_write_is_undone(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """When a later record write fails, the earlier ones are put back."""
    api = backend_modules.api
    made = variant_board(
        [
            Part("R1", records=(RecordSpec("A", (("LCSC", "C2"),)),)),
            Part("R2"),
        ],
        VARIANTS,
    )
    backend = made.backend
    before = backend.snapshot()
    r1, r2 = before.components
    made.fail_writes("R2")

    with pytest.raises(
        api.EditRejected, match='^Writing R2 in design variant "A" failed: .*put back'
    ):
        backend.apply(
            "assign",
            [
                api.variant_edit(r1, "A", set_fields=(("LCSC", "C9"),)),
                api.variant_edit(r2, "A", set_fields=(("LCSC", "C9"),)),
            ],
        )
    assert backend.snapshot() == before
