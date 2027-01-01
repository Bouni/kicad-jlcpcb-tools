"""The board records and the in-memory backend."""

from collections.abc import Iterator
from dataclasses import replace
from types import ModuleType, SimpleNamespace

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def backend() -> Iterator[SimpleNamespace]:
    """Load the backend package under a scoped name, without KiCad or wx."""
    names = ("kicad_backend", "records", "fake", "edits")
    with load_siblings(
        "_kicad_backend_tests",
        ("kicad_backend", *(f"kicad_backend.{name}" for name in names[1:])),
        {},
    ) as modules:
        yield SimpleNamespace(
            api=modules["kicad_backend"],
            **{name: modules[f"kicad_backend.{name}"] for name in names[1:]},
        )


def _snapshot(backend: SimpleNamespace, *components: object) -> object:
    """Read a fake board holding ``components``."""
    return backend.fake.FakeBackend(components).snapshot()


def test_components_keep_board_order_and_references_may_repeat(
    backend: SimpleNamespace,
) -> None:
    """Lookups by reference return every match in the order the board lists them."""
    fake = backend.fake
    second = fake.component("R1", uuid="b-second", value="22k")
    first = fake.component("R1", uuid="a-first", value="10k")
    other = fake.component("C1")
    snapshot = _snapshot(backend, second, first, other)

    assert snapshot.components == (second, first, other)
    assert snapshot.by_reference("R1") == (second, first)
    assert snapshot.by_reference("R9") == ()
    assert snapshot.get("a-first") is first
    with pytest.raises(KeyError):
        snapshot.get("missing")


@pytest.mark.parametrize(
    "problem, message",
    [
        ("empty uuid", "a UUID for every footprint"),
        ("default not first", "Default first"),
        ("duplicate variant", "Default first"),
        ("missing state", "one state per variant"),
    ],
)
def test_an_incomplete_or_ambiguous_snapshot_is_rejected(
    backend: SimpleNamespace, problem: str, message: str
) -> None:
    """A snapshot lists Default first and gives every footprint a UUID and every variant."""
    records, fake = backend.records, backend.fake
    default = records.VariantDefinition("", "Default")
    variants = (default,)
    components = [fake.component("R1", uuid="u1"), fake.component("R2", uuid="u2")]
    if problem == "empty uuid":
        components[1] = fake.component("R2", uuid="")
    elif problem == "default not first":
        variants = (records.VariantDefinition("A", "A"), default)
    elif problem == "duplicate variant":
        variants = (default, default)
    else:
        variants = (default, records.VariantDefinition("A", "A"))
    with pytest.raises(ValueError, match=message):
        records.BoardSnapshot(fake.board_info(), variants, tuple(components), (0, 0))


def test_states_are_frozen(backend: SimpleNamespace) -> None:
    """Field maps cannot be edited through a record."""
    records = backend.records
    state = records.component_state(
        [records.FieldRecord("LCSC", "C1", False)], dnp=True
    )
    with pytest.raises(TypeError):
        state.fields["LCSC"] = records.FieldRecord("LCSC", "C2", False)  # type: ignore[index]
    assert (state.dnp, state.exclude_from_bom, state.exclude_from_pos) == (
        True,
        False,
        False,
    )
    assert (state.replaced_fields, state.duplicate_names) == ((), ())


def test_a_repeated_field_name_resolves_as_kicad_reopens_the_board(
    backend: SimpleNamespace,
) -> None:
    """The later field takes the earlier one's place; the earlier one is kept apart.

    KiCad's footprint dialog accepts a second field with a name the
    footprint already has. On reopening the board, KiCad sets the first
    field of that name to each later one's text and visibility in turn.
    """
    field = backend.records.FieldRecord
    state = backend.records.component_state(
        [
            field("A", "a1", True),
            field("LCSC", "C1", True),
            field("MPN", "X", True),
            field("LCSC", "C2", False),
            field("A", "a2", True),
            field("LCSC", "C3", True),
        ]
    )

    assert list(state.fields.values()) == [
        field("A", "a2", True),
        field("LCSC", "C3", True),
        field("MPN", "X", True),
    ]
    assert state.replaced_fields == (
        field("LCSC", "C1", True),
        field("A", "a1", True),
        field("LCSC", "C2", False),
    )
    assert state.duplicate_names == ("LCSC", "A")


def test_a_replaced_field_needs_a_field_of_its_name(
    backend: SimpleNamespace,
) -> None:
    """A state built by hand cannot record a replaced field with no successor."""
    records = backend.records
    field = records.FieldRecord("LCSC", "C1", False)
    with pytest.raises(ValueError, match="later field of its name"):
        records.ComponentState(
            {"LCSC": field},
            False,
            False,
            False,
            (records.FieldRecord("MPN", "X", True),),
        )


@pytest.mark.parametrize(
    "change",
    [
        {"fields": {"LCSC": "C2"}},
        {"fields": (("LCSC", "C0"), ("LCSC", "C1"))},
        {"hidden": ()},
        {"dnp": True},
        {"exclude_from_bom": True},
        {"exclude_from_pos": True},
    ],
)
def test_a_revision_names_exactly_one_state(
    backend: SimpleNamespace, change: dict[str, object]
) -> None:
    """Equal states share a revision; any field text, visibility or flag changes it.

    A footprint holding two LCSC fields reads with the later one, as the
    plain footprint does, and still has another revision.
    """
    fake = backend.fake
    options: dict[str, object] = {"fields": {"LCSC": "C1"}, "hidden": ("LCSC",)}
    base = fake.component("R1", **options)
    same = fake.component("R1", uuid="another", **options)
    changed = fake.component("R1", **{**options, **change})

    assert base.default.revision == same.default.revision
    assert len(base.default.revision) == 64
    assert changed.default.revision != base.default.revision


def test_a_revision_covers_field_names(backend: SimpleNamespace) -> None:
    """The same text under another name is another state."""
    records = backend.records
    base = records.component_state([records.FieldRecord("LCSC", "C1", False)])
    renamed = records.component_state([records.FieldRecord("JLCPCB", "C1", False)])

    assert renamed.revision != base.revision


def test_a_footprints_revision_tells_it_from_another_that_takes_its_key(
    backend: SimpleNamespace,
) -> None:
    """An edit quotes its footprint's UUID, the UUID's count, package, symbol, side and state."""
    fake = backend.fake
    options: dict[str, str] = {
        "uuid": "u",
        "footprint": "Lib:R_0603",
        "schematic_path": "/s",
    }
    base = fake.component("R1", **options)
    others = [
        replace(base, uuid="v"),
        replace(base, uuid_count=2),
        replace(base, footprint_lib_id="Lib:R_1206"),
        replace(base, schematic_path="/t"),
        replace(base, side="bottom"),
        fake.component("R1", fields={"LCSC": "C1"}, **options),
    ]

    assert fake.component("R1", **options).revision == base.revision
    revisions = {base.revision, *(other.revision for other in others)}
    assert len(revisions) == 1 + len(others)


def test_a_state_keys_fields_by_name(backend: SimpleNamespace) -> None:
    """A state built without component_state cannot mislabel a field."""
    records = backend.records
    field = records.FieldRecord("LCSC", "C1", False)
    with pytest.raises(ValueError, match="keyed by their names"):
        records.ComponentState({"MPN": field}, False, False, False)


def test_a_revision_is_computed_when_first_read(backend: SimpleNamespace) -> None:
    """Reads that never quote a revision never compute one; the first read keeps it.

    Equal states built either way share it.
    """
    records = backend.records
    field = records.FieldRecord("LCSC", "C1", False)
    state = records.ComponentState({"LCSC": field}, True, False, False)
    assert state._revision == ""

    revision = state.revision

    assert state._revision == revision
    assert revision == records.component_state([field], dnp=True).revision
    assert state == records.component_state([field], dnp=True)


def test_fake_components_list_fields_as_kicad_does(backend: SimpleNamespace) -> None:
    """Reference and Value, the hidden Datasheet and Description, then user fields."""
    record = backend.fake.component(
        "R1", value="10k", fields={"LCSC": "C1", "MPN": "X"}, hidden=("LCSC",)
    )
    assert [
        (field.name, field.text, field.visible)
        for field in record.default.fields.values()
    ] == [
        ("Reference", "R1", True),
        ("Value", "10k", True),
        ("Datasheet", "", False),
        ("Description", "", False),
        ("LCSC", "C1", False),
        ("MPN", "X", True),
    ]


def test_fake_components_can_repeat_a_field_name(backend: SimpleNamespace) -> None:
    """A name given again adds a second field after the others, as KiCad's dialog can."""
    record = backend.fake.component(
        "R1",
        fields=(("LCSC", "C1"), ("MPN", "X"), ("LCSC", "C2")),
        hidden=("LCSC",),
    )
    state = record.default
    assert [(field.name, field.text) for field in state.fields.values()][4:] == [
        ("LCSC", "C2"),
        ("MPN", "X"),
    ]
    assert state.replaced_fields == (backend.records.FieldRecord("LCSC", "C1", False),)
    assert state.duplicate_names == ("LCSC",)


def test_fake_fields_named_like_a_mandatory_field_repeat_it(
    backend: SimpleNamespace,
) -> None:
    """A footprint field named "Value" comes after KiCad's own Value, as a repeat."""
    state = backend.fake.component("R1", value="10k", fields={"Value": "22k"}).default
    assert state.fields["Value"].text == "22k"
    assert state.replaced_fields == (backend.records.FieldRecord("Value", "10k", True),)
    assert state.duplicate_names == ("Value",)


def test_a_records_states_cannot_change_after_it_is_made(
    backend: SimpleNamespace,
) -> None:
    """A snapshot indexes its records, so their states and pads stay as read."""
    fake = backend.fake
    record = fake.component("R1", pads=[fake.pad()])

    with pytest.raises(TypeError):
        record.states["Alternative"] = record.default  # type: ignore[index]
    assert record.pads == (fake.pad(),)


def test_fake_pad_holes_follow_their_kind(backend: SimpleNamespace) -> None:
    """Plated through and bare holes have holes; SMD and connector pads do not."""
    fake = backend.fake
    assert fake.pad() == backend.records.PadRecord(
        "smd",
        False,
        "",
        (0, 0),
        (1_000_000, 1_000_000),
        0.0,
        "rect",
        "",
        True,
        (-500_000, -500_000, 500_000, 500_000),
    )
    placed = fake.pad(position_nm=(10, 20), size_nm=(4, 6))
    assert placed.bbox_nm == (8, 17, 12, 23)
    turned = fake.pad(position_nm=(10, 20), size_nm=(4, 6), orientation_deg=90.0)
    assert turned.bbox_nm == (7, 18, 13, 22)
    assert fake.pad(bbox_nm=(1, 2, 3, 4)).bbox_nm == (1, 2, 3, 4)
    assert fake.pad("pth").has_hole and fake.pad("npth").has_hole
    assert not fake.pad("conn").has_hole
    assert fake.pad("smd", has_hole=True).has_hole


def test_a_closed_fake_board_raises_board_changed(backend: SimpleNamespace) -> None:
    """Closing the board fails reads and edits the way a real backend does."""
    board = backend.fake.FakeBackend([backend.fake.component("R1")])
    (r1,) = board.snapshot().components
    assert board.snapshot().info is board.info() is board.board
    assert board.reads == 2
    board.board = None
    with pytest.raises(backend.api.BoardChanged):
        board.info()
    with pytest.raises(backend.api.BoardChanged):
        board.snapshot()
    edit = backend.api.default_edit(r1, flags=(("exclude_from_bom", True),))
    with pytest.raises(backend.api.BoardChanged):
        board.edits_needed([edit])
    with pytest.raises(backend.api.BoardChanged):
        board.apply("edit", [edit])
    assert board.applied == []
    assert issubclass(backend.api.BoardChanged, backend.api.BackendError)
    assert issubclass(backend.api.BackendError, RuntimeError)


@pytest.mark.parametrize("variant", ["", "Lite", "Pro"])
def test_a_fake_view_shows_the_variant_asked_for(
    backend: SimpleNamespace, variant: str
) -> None:
    """And not the editor's, so a mixed-up one fails a test as it would in KiCad."""
    board = backend.fake.FakeBackend(
        [backend.fake.component("R1")],
        variants=[backend.records.VariantDefinition(n, n) for n in ("Lite", "Pro")],
        current_variant="Pro",
    )
    view = board.board_view(variant)
    assert view.variant == variant
    plotted = view.layer_plotter("_builtin_default").plot("F.Cu")
    assert f"of {variant or 'Default'} in" in plotted
    assert not view.board_changed()
    assert board.snapshot().current_variant == "Pro"


def test_a_fake_standing_for_an_older_kicad_has_no_views(
    backend: SimpleNamespace,
) -> None:
    """Shared code that asks for one there fails its test, as it would in KiCad."""
    board = backend.fake.FakeBackend()
    board.capabilities = replace(board.capabilities, kicad_version="9.0")
    with pytest.raises(backend.api.Unsupported, match="KiCad 9 has no design"):
        board.board_view("")


def test_a_fake_standing_for_an_older_kicad_plots_no_layers(
    backend: SimpleNamespace,
) -> None:
    """Its message names the KiCad it takes, as the real one's does."""
    board = backend.fake.FakeBackend()
    board.capabilities = replace(board.capabilities, layer_plots=False)
    with pytest.raises(backend.api.Unsupported, match="need KiCad 10"):
        board.layer_plotter("_builtin_default")


def test_a_fake_plotter_plots_neither_another_board_nor_one_edited_since(
    backend: SimpleNamespace,
) -> None:
    """Code that keeps a plotter or its plots too long fails its test."""
    fake = backend.fake
    board = fake.FakeBackend([fake.component("R1", value="1k")])
    first = board.layer_plotter("_builtin_default")
    plotted = first.plot("F.Cu")
    board.components = (fake.component("R1", value="2k"),)
    second = board.layer_plotter("_builtin_default")
    assert first.plot("F.Cu") == plotted != second.plot("F.Cu")

    board.board = fake.board_info("/project/other.kicad_pcb", token="other")
    for plotter in (first, second):
        with pytest.raises(backend.api.BoardChanged):
            plotter.plot("F.Cu")


@pytest.mark.parametrize("layer", ["In31.Cu", "In99.Cu", "User.46", "User.99"])
def test_a_fake_has_no_more_layers_than_kicad(
    backend: SimpleNamespace, layer: str
) -> None:
    """KiCad 10 has 30 inner copper layers and 45 of the user's."""
    plotter = backend.fake.FakeBackend().layer_plotter("_builtin_default")
    assert plotter.plot("In30.Cu")
    assert plotter.plot("User.45")
    with pytest.raises(backend.api.BackendError, match="has no layer"):
        plotter.plot(layer)


def test_a_fake_plotter_says_where_the_edges_are(backend: SimpleNamespace) -> None:
    """The box around everything holds them."""
    board = backend.fake.FakeBackend()
    edges = (0, 0, 40_000_000, 30_000_000)
    board.copper = replace(board.copper, bounds_nm=edges)
    plotter = board.layer_plotter("_builtin_default")
    assert plotter.edges_nm == edges
    left, top, right, bottom = plotter.extent_nm
    assert left <= 0 and top <= 0 and right >= edges[2] and bottom >= edges[3]


def test_a_fake_view_is_not_compared_with_another_board(
    backend: SimpleNamespace,
) -> None:
    """As a real backend's is not, even with one holding the same footprints."""
    board = backend.fake.FakeBackend([backend.fake.component("R1")])
    view = board.board_view("")
    assert not view.text_variables_changed()
    board.text_variables["REVISION"] = "2"
    assert view.text_variables_changed()
    assert not view.board_changed()
    board.board = backend.fake.board_info(token="another board")
    for changed in (view.board_changed, view.text_variables_changed):
        with pytest.raises(backend.api.BoardChanged, match="closed, replaced"):
            changed()


def test_footprints_sharing_a_uuid_keep_it_and_are_keyed_apart(
    backend: SimpleNamespace,
) -> None:
    """Each keeps its UUID; the second with one is keyed "#2", in board order.

    KiCad gives every footprint its own UUID, but a board file can hold two
    with one, and KiCad keeps both when it opens the file. Each counts the
    footprints with its UUID; a footprint that needs no change is kept.
    """
    fake = backend.fake
    first, other, second = (
        fake.component("R1", uuid="same"),
        fake.component("C1", uuid="c1"),
        fake.component("R2", uuid="same"),
    )
    snapshot = fake.FakeBackend([first, other, second]).snapshot()

    assert [
        (c.reference, c.uuid, c.key, c.uuid_count) for c in snapshot.components
    ] == [
        ("R1", "same", "same", 2),
        ("C1", "c1", "c1", 1),
        ("R2", "same", "same#2", 2),
    ]
    assert snapshot.get("c1") is other
    assert snapshot.get("same#2").reference == "R2"
    assert snapshot.by_reference("R2") == (snapshot.get("same#2"),)


def test_footprint_keys_count_each_uuid_in_board_order(
    backend: SimpleNamespace,
) -> None:
    """The nth footprint with a UUID gets "#n"; the first keeps the bare UUID."""
    assert backend.records.footprint_keys(["a", "b", "a", "a", "b"]) == [
        "a",
        "b",
        "a#2",
        "a#3",
        "b#2",
    ]


def test_variant_definitions_have_one_home(backend: SimpleNamespace) -> None:
    """The variant adapter reuses the record type instead of declaring its own."""
    with load_siblings(
        "_kicad_backend_variant_tests",
        ("variant.assembly", "kicad_backend.records"),
        {},
    ) as loaded:
        assembly: ModuleType = loaded["variant.assembly"]
        records: ModuleType = loaded["kicad_backend.records"]
        assert assembly.VariantDefinition is records.VariantDefinition


def test_an_edit_holds_its_operations_as_tuples(backend: SimpleNamespace) -> None:
    """Lists given to an edit become tuples, so a batch cannot change once made."""
    edit = backend.records.ComponentEdit(
        "uuid",
        "revision",
        set_fields=[["LCSC", "C1"]],
        field_visibility=[["LCSC", False]],
        flags=[["exclude_from_bom", True]],
    )

    assert edit.set_fields == (("LCSC", "C1"),)
    assert edit.field_visibility == (("LCSC", False),)
    assert edit.flags == (("exclude_from_bom", True),)


@pytest.mark.parametrize("given", ["Value", {"Value": False}, (("Value", False),)])
def test_an_edit_refuses_fields_to_drop_not_given_as_names(
    backend: SimpleNamespace, given: object
) -> None:
    """A string would drop one field per letter, and a mapping its keys, so both are refused."""
    with pytest.raises(TypeError, match="field names"):
        backend.records.ComponentEdit("uuid", "revision", variant="A", use_base=given)


@pytest.mark.parametrize(
    ("operation", "given"),
    [
        ("set_fields", {"LCSC": "C1"}),
        ("set_fields", ("LCSC", "C1")),
        ("field_visibility", {"LCSC": False}),
        ("flags", {"dnp": True}),
        ("flags", "dnp"),
        ("set_fields", ({"LCSC": "C999", "Value": "22k"},)),
        ("flags", (("dnp",),)),
    ],
)
def test_an_edit_refuses_operations_not_given_as_pairs(
    backend: SimpleNamespace, operation: str, given: object
) -> None:
    """A mapping or a bare pair would be split into letters, so it is refused as made."""
    with pytest.raises(TypeError, match="pairs"):
        backend.records.ComponentEdit("uuid", "revision", **{operation: given})


def test_a_default_edit_names_the_footprints_key_and_quotes_its_revision(
    backend: SimpleNamespace,
) -> None:
    """The second footprint sharing a UUID is addressed by its own key."""
    fake = backend.fake
    snapshot = fake.FakeBackend(
        [fake.component("R1", uuid="shared"), fake.component("R2", uuid="shared")]
    ).snapshot()
    second = snapshot.components[1]

    edit = backend.records.default_edit(second, flags=(("exclude_from_pos", True),))

    assert (edit.key, edit.based_on, edit.flags) == (
        "shared#2",
        second.revision,
        (("exclude_from_pos", True),),
    )


@pytest.mark.parametrize(
    "operations",
    [
        {"set_fields": (("LCSC", 1),)},
        {"set_fields": (("", "C1"),)},
        {"set_fields": (("LCSC", "C1"), ("LCSC", "C2"))},
        {"field_visibility": (("LCSC", 0),)},
        {"flags": (("exclude_from_bom", 1),)},
        {"flags": (("exclude_from_bom", True), ("exclude_from_bom", False))},
        {"flags": (("dnp", True), ("dnp", False))},
        {"use_base": ("LCSC",)},
        {"variant": "A", "use_base": ("",)},
        {"variant": "A", "use_base": ("LCSC", "LCSC")},
        {"variant": "A", "use_base": ("LCSC",), "set_fields": (("LCSC", "C1"),)},
        {"variant": "A", "field_visibility": (("LCSC", False),)},
        {"variant": 1},
    ],
)
def test_a_malformed_edit_is_rejected_before_the_board_is_read(
    backend: SimpleNamespace, operations: dict[str, object]
) -> None:
    """Text, names and flags are checked by type, once, for every backend."""
    edit = backend.records.ComponentEdit("uuid", "revision", **operations)

    with pytest.raises(backend.api.EditRejected):
        backend.edits.check_batch([edit])
    with pytest.raises(backend.api.EditRejected):
        backend.edits.check_batch(["not an edit"])


def test_a_set_field_keeps_its_place_and_a_new_one_goes_last(
    backend: SimpleNamespace,
) -> None:
    """Visibility stays unless the edit changes it; new fields follow the rule given."""
    state = backend.fake.component("R1", fields={"LCSC": "C1", "MPN": "X"}).default
    edit = backend.records.ComponentEdit(
        "uuid", state.revision, set_fields=(("JLC", "C2"), ("LCSC", "C3"))
    )

    shown = backend.edits.edited_state(state, edit)
    hidden = backend.edits.edited_state(state, edit, new_fields_shown=False)

    assert [(f.name, f.text, f.visible) for f in shown.fields.values()][4:] == [
        ("LCSC", "C3", True),
        ("MPN", "X", True),
        ("JLC", "C2", True),
    ]
    assert hidden.fields["JLC"].visible is False
    assert backend.edits.same_state(shown, shown)
    assert not backend.edits.same_state(shown, hidden)
    assert (
        backend.edits.edited_state(
            state, backend.records.ComponentEdit("uuid", state.revision)
        ).revision
        == state.revision
    )


def test_same_state_compares_a_repeated_names_fields_in_order(
    backend: SimpleNamespace,
) -> None:
    """Fields of one name holding swapped texts are another state; names may move."""
    records = backend.records

    def state(*fields: tuple[str, str]) -> object:
        return records.component_state(
            records.FieldRecord(name, text, True) for name, text in fields
        )

    first = state(("LCSC", "C1"), ("MPN", "X"), ("LCSC", "C2"))
    swapped = state(("LCSC", "C2"), ("MPN", "X"), ("LCSC", "C1"))
    moved = state(("MPN", "X"), ("LCSC", "C1"), ("LCSC", "C2"))

    assert not backend.edits.same_state(first, swapped)
    assert backend.edits.same_state(first, moved)


def test_the_fake_writes_only_what_changes_and_records_each_batch(
    backend: SimpleNamespace,
) -> None:
    """A no-op edit is not written, so a write failure set on it never fires.

    A batch that changes nothing is not recorded, as KiCad gives it no undo
    step.
    """
    fake = backend.fake
    board = fake.FakeBackend([fake.component("R1"), fake.component("R2")])
    r1, r2 = board.snapshot().components
    board.fail_writes.add(r2.key)
    edits = [
        backend.records.default_edit(r1, flags=(("exclude_from_bom", True),)),
        backend.records.default_edit(r2, flags=(("exclude_from_bom", False),)),
    ]

    after = board.apply("mark R1", edits)

    assert board.applied == ["mark R1"]
    assert after.get(r1.key).default.exclude_from_bom
    assert after.get(r2.key) == r2
    assert board.reads == 2
    r1 = after.get(r1.key)
    unchanged = board.apply(
        "mark R1 again",
        [backend.records.default_edit(r1, flags=(("exclude_from_bom", True),))],
    )
    assert board.applied == ["mark R1"]
    assert unchanged.get(r1.key) == r1


def test_an_edit_to_a_repeated_name_digests_as_the_written_footprint_reads(
    backend: SimpleNamespace,
) -> None:
    """Every field of the name is written, and the revision is the one a read gives.

    The state records each later field where it replaced an earlier one, so
    the edited state resolves and digests like the footprint read in its own
    order once every field is written.
    """
    records = backend.records
    order = [
        ("Reference", "R1"),
        ("LCSC", "C1"),
        ("MPN", "X"),
        ("MPN", "Y"),
        ("LCSC", "C2"),
        ("LCSC", "C3"),
    ]
    state = records.component_state(
        records.FieldRecord(name, text, True) for name, text in order
    )
    edit = records.ComponentEdit(
        "uuid", state.revision, set_fields=(("LCSC", "C9"), ("JLC", "C4"))
    )
    written = [(name, "C9" if name == "LCSC" else text) for name, text in order]

    assert backend.edits.edited_state(state, edit) == records.component_state(
        records.FieldRecord(name, text, True)
        for name, text in (*written, ("JLC", "C4"))
    )
    assert backend.edits.copies(state)["LCSC"] == [
        ("C1", True),
        ("C2", True),
        ("C3", True),
    ]


def test_each_field_of_a_name_held_three_times_keeps_its_own_visibility(
    backend: SimpleNamespace,
) -> None:
    """The third field of a name is rebuilt from the third, not the second."""
    records = backend.records
    order = [("LCSC", "C1", True), ("LCSC", "C2", False), ("LCSC", "C3", True)]
    state = records.component_state(records.FieldRecord(*field) for field in order)
    edit = records.ComponentEdit("uuid", state.revision, set_fields=(("LCSC", "C9"),))

    edited = backend.edits.edited_state(state, edit)

    assert backend.edits.copies(edited)["LCSC"] == [
        ("C9", True),
        ("C9", False),
        ("C9", True),
    ]
    assert edited == records.component_state(
        records.FieldRecord(name, "C9", shown) for name, _text, shown in order
    )


def test_a_variant_state_puts_its_overrides_in_place(backend: SimpleNamespace) -> None:
    """Overridden fields keep their place and visibility; the variant's own go last, hidden."""
    records = backend.records
    default = backend.fake.component(
        "R1", fields={"LCSC": "C1", "MPN": "A"}, hidden=("LCSC",), dnp=True
    ).default
    state = records.variant_state(
        default,
        {"LCSC": "C2", "Note": "fit"},
        dnp=False,
        exclude_from_bom=True,
        exclude_from_pos=False,
        own_record=True,
    )

    assert [(f.name, f.text, f.visible) for f in state.fields.values()] == [
        *(
            (f.name, "C2" if f.name == "LCSC" else f.text, f.visible)
            for f in default.fields.values()
        ),
        ("Note", "fit", False),
    ]
    assert state.overridden == {"LCSC", "Note"}
    assert (state.dnp, state.exclude_from_bom, state.exclude_from_pos) == (
        False,
        True,
        False,
    )
    assert state.replaced_fields == default.replaced_fields


def test_a_variant_overrides_only_fields_its_state_holds(
    backend: SimpleNamespace,
) -> None:
    """A state cannot claim an override for a field it does not hold."""
    records = backend.records
    with pytest.raises(ValueError, match="overrides only fields"):
        records.ComponentState({}, False, False, False, (), frozenset({"LCSC"}))


def test_an_override_is_part_of_a_variants_revision(backend: SimpleNamespace) -> None:
    """The variant's own text and the footprint's same text are two states.

    A Default state, which overrides nothing, keeps the revision it had
    before variants were read.
    """
    records = backend.records
    default = backend.fake.component("R1", fields={"LCSC": "C1"}).default
    same_text = records.variant_state(
        default,
        {"LCSC": "C1"},
        dnp=default.dnp,
        exclude_from_bom=default.exclude_from_bom,
        exclude_from_pos=default.exclude_from_pos,
        own_record=True,
    )

    assert same_text.fields == default.fields
    assert same_text.revision != default.revision
    assert default.revision == records.component_state(default.fields.values()).revision


def test_a_record_of_its_own_is_part_of_a_variants_revision(
    backend: SimpleNamespace,
) -> None:
    """A record whose flags are the footprint's is another state from no record.

    The record's flags no longer follow the footprint's. A variant without
    one has the footprint's own revision.
    """
    records = backend.records
    default = backend.fake.component("R1", fields={"LCSC": "C1"}, dnp=True).default
    flags = {
        "dnp": default.dnp,
        "exclude_from_bom": default.exclude_from_bom,
        "exclude_from_pos": default.exclude_from_pos,
    }
    following = records.variant_state(default, {}, **flags, own_record=False)
    held = records.variant_state(default, {}, **flags, own_record=True)

    assert following == default
    assert following.revision == default.revision
    assert held.own_record
    assert held != following
    assert held.revision != following.revision


def test_a_variants_revision_follows_its_state_and_the_footprint(
    backend: SimpleNamespace,
) -> None:
    """A record for one variant changes that variant's revision, not another's.

    Default's is the footprint's own revision.
    """
    fake, records = backend.fake, backend.records
    component = fake.component("R1", uuid="u")
    definitions = [records.VariantDefinition(n, n) for n in ("A", "B")]

    def read(**variant_records: object) -> object:
        made = fake.FakeBackend(
            [component],
            variants=definitions,
            records={("u", name): record for name, record in variant_records.items()},
        )
        return made.snapshot().components[0]

    plain = read()
    held = read(A=fake.VariantRecord({"LCSC": "C1"}))

    assert held.variant_revision("") == held.revision == plain.revision
    assert held.variant_revision("B") == plain.variant_revision("B")
    assert held.variant_revision("A") != plain.variant_revision("A")
    assert plain.variant_revision("A") != plain.variant_revision("B")


def test_the_fake_reads_its_variants_records(backend: SimpleNamespace) -> None:
    """A variant without a record shows the footprint's own state; one with a record, its own.

    The board says it has design variants once it defines one; the current
    variant is the editor's.
    """
    fake, records = backend.fake, backend.records
    component = fake.component("R1", uuid="u", exclude_from_bom=True)
    made = fake.FakeBackend(
        [component],
        variants=[records.VariantDefinition("A", "A", "Production")],
        records={("u", "A"): fake.VariantRecord({"LCSC": "C9"}, dnp=True)},
        current_variant="A",
    )
    snapshot = made.snapshot()
    (read,) = snapshot.components

    assert made.info().has_variants and snapshot.info == made.info()
    assert [(v.name, v.label, v.description) for v in snapshot.variants] == [
        ("", "Default", ""),
        ("A", "A", "Production"),
    ]
    assert snapshot.current_variant == "A"
    state = read.states["A"]
    assert state.fields["LCSC"].text == "C9" and state.overridden == {"LCSC"}
    assert (state.dnp, state.exclude_from_bom) == (True, False)
    assert read.default == component.default
    assert not fake.FakeBackend([component]).info().has_variants


def test_the_fake_board_says_it_has_variants_while_it_defines_one(
    backend: SimpleNamespace,
) -> None:
    """Variants given after the board is made, or a board replaced, still count."""
    fake, records = backend.fake, backend.records
    made = fake.FakeBackend([fake.component("R1", uuid="u")])
    assert not made.info().has_variants

    made.variants = (records.VariantDefinition("A", "A"),)
    assert made.info().has_variants and made.snapshot().info.has_variants

    made.board = fake.board_info(token="t2")
    assert made.info().has_variants

    made.variants = ()
    assert not made.info().has_variants
