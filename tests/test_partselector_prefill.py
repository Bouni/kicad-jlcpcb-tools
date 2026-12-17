"""The part selector opens on the first field search that finds parts."""

from collections.abc import Iterator
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from . import test_partselector_typed_lcsc as typed, test_window_layout as layout_ui
from .wx_harness import load_siblings

# The selector constructor needs its module's autouse board and callback cleanup,
# which pytest does not discover through a module import.
layout_lifecycle = layout_ui._clear_callbacks
partselector = layout_ui.partselector

MPN = "LM358DR"
PART_NUMBER = "ACME-0042"
OWN = "LM358 SOIC-8"


@pytest.fixture
def prefill() -> Iterator[ModuleType]:
    """Load the real field searches the windows hand the selector."""
    with load_siblings("_partselector_prefill", ("search_prefill",), {}) as modules:
        yield modules["search_prefill"]


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Stand in for the main window, with a catalog that finds chosen keywords.

    ``catalog.found`` maps a keyword to the parts it finds: an LCSC number
    for a part whose MPN is the keyword itself, or an ``(lcsc, mpn)`` pair.
    ``catalog.searches`` records every keyword searched, in order, and
    ``catalog.luminance`` is the window background's.
    """
    window = layout_ui._Dialog()
    window.scale_factor = 2
    window.display_index = 0
    catalog = SimpleNamespace(found={}, searches=[], available=True, luminance=0.9)

    def search(parameters: dict[str, Any]) -> list[tuple[str, ...]]:
        keyword = parameters["keyword"]
        catalog.searches.append(keyword)
        rows = []
        for part in catalog.found.get(keyword, ()):
            lcsc, mpn = part if isinstance(part, tuple) else (part, keyword)
            row = dict(zip(partselector.DB_FIELDS, typed._row(lcsc)))
            row["MFR.Part"] = mpn
            rows.append(tuple(row[field] for field in partselector.DB_FIELDS))
        return rows

    catalog.parent = SimpleNamespace(
        window=window,
        display_index=0,
        scale_factor=2,
        settings={"partselector": {}},
        library=SimpleNamespace(
            categories=[],
            get_subcategories=lambda _category: [],
            search=search,
            is_download_running=lambda: False,
        ),
        is_catalog_available=lambda: catalog.available,
        _catalog_get_part_details=lambda _lcsc, **_kwargs: {},
        save_settings=MagicMock(),
        _part_selector=None,
    )
    control = layout_ui._control(scale=2, client_width=0, stretch=True)
    monkeypatch.setattr(partselector.dv.DataViewCtrl, "return_value", control)
    monkeypatch.setattr(partselector.dv.DataViewCtrl, "side_effect", None)
    monkeypatch.setattr(partselector.wx.TextCtrl, "side_effect", typed._text_control)
    for control_type in (partselector.wx.Button, partselector.wx.StaticText):
        monkeypatch.setattr(
            control_type, "side_effect", lambda *_args, **_kwargs: MagicMock()
        )
    monkeypatch.setattr(
        partselector.wx, "EventBlocker", lambda _control: nullcontext(), raising=False
    )
    monkeypatch.setattr(partselector.wx, "Colour", lambda *rgb: rgb, raising=False)
    background = SimpleNamespace(GetLuminance=lambda: catalog.luminance)
    monkeypatch.setattr(
        partselector.wx,
        "SystemSettings",
        SimpleNamespace(GetColour=lambda _key: background),
        raising=False,
    )
    yield catalog
    layout_ui._drain_callbacks()


def _open(catalog: Any, parts: dict[str, str], prefill: Any = ()) -> Any:
    """Construct the real selector for ``parts`` with its field searches."""
    selector = object.__new__(partselector.PartSelectorDialog)
    partselector.PartSelectorDialog.__init__(
        selector, catalog.parent, parts, prefill=prefill
    )
    catalog.parent._part_selector = selector
    return selector


def _note(selector: Any) -> str:
    """Return the note's text while it shows, or "" while it is hidden."""
    note = selector.prefill_note
    if not note.Show.call_args or not note.Show.call_args.args[0]:
        return ""
    return note.SetLabelText.call_args.args[0]


def _count(selector: Any) -> str:
    """Return the result count's text."""
    return selector.result_count.SetLabel.call_args.args[0]


def _typed(selector: Any, text: str) -> None:
    """Edit the box as a user does, which reports the edit to the selector."""
    selector.keyword.ChangeValue(text)
    selector.search_dwell(SimpleNamespace(GetEventObject=lambda: selector.keyword))


def test_the_first_field_search_that_finds_parts_is_kept(
    catalog: Any, prefill: ModuleType
) -> None:
    """The MPN finds its part, so nothing else is searched and no note shows."""
    catalog.found = {MPN: ["C7950"], PART_NUMBER: ["C1"], OWN: ["C2"]}

    selector = _open(
        catalog,
        {"U1": OWN},
        (
            prefill.FieldPrefill("MPN", MPN),
            prefill.FieldPrefill("PART NUMBER", PART_NUMBER),
        ),
    )

    assert catalog.searches == [MPN]
    assert selector.keyword.GetValue() == MPN
    assert _note(selector) == ""
    selector.prefill_note.Show.assert_not_called()


def test_a_search_that_finds_nothing_falls_through_and_is_named(
    catalog: Any, prefill: ModuleType
) -> None:
    """The PART NUMBER is tried after an MPN the catalog lacks, and kept."""
    catalog.found = {PART_NUMBER: ["C1"], OWN: ["C2"]}

    selector = _open(
        catalog,
        {"U1": OWN},
        (
            prefill.FieldPrefill("MPN", MPN),
            prefill.FieldPrefill("PART NUMBER", PART_NUMBER),
        ),
    )

    assert catalog.searches == [MPN, PART_NUMBER]
    assert selector.keyword.GetValue() == PART_NUMBER
    assert _note(selector) == f'No part is named by MPN "{MPN}".'


def test_the_parts_own_search_is_kept_whatever_it_finds(
    catalog: Any, prefill: ModuleType
) -> None:
    """When every field search misses, the value and package are the search."""
    selector = _open(
        catalog,
        {"U1": OWN},
        (
            prefill.FieldPrefill("MPN", MPN),
            prefill.FieldPrefill("PART NUMBER", PART_NUMBER),
        ),
    )

    assert catalog.searches == [MPN, PART_NUMBER, OWN]
    assert selector.keyword.GetValue() == OWN
    assert _note(selector) == (
        f'No part is named by MPN "{MPN}" or PART NUMBER "{PART_NUMBER}".'
    )


@pytest.mark.parametrize(
    ("found", "kept"),
    [
        pytest.param([("C7950", "lm358dr")], True, id="exact-any-case"),
        pytest.param([("C7950", "LM358DR-ACME")], True, id="begins-an-mpn"),
        pytest.param([("C1", "XLM358DR")], False, id="inside-an-mpn"),
        pytest.param([("C358", "CR0402FF4221G")], False, id="lcsc-number-only"),
    ],
)
def test_a_field_search_is_kept_only_for_a_part_it_names(
    catalog: Any, prefill: ModuleType, found: list[tuple[str, str]], kept: bool
) -> None:
    """A word found elsewhere in a part, its LCSC number say, is not that part."""
    catalog.found = {MPN: found, OWN: ["C2"]}

    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))

    assert catalog.searches == ([MPN] if kept else [MPN, OWN])
    assert selector.keyword.GetValue() == (MPN if kept else OWN)
    assert _note(selector) == ("" if kept else f'No part is named by MPN "{MPN}".')


def test_a_part_named_by_the_text_is_any_mpn_it_begins() -> None:
    """Case and runs of whitespace in the catalog's MPN are ignored."""
    assert partselector.names_part("LM358DR", ["NE5532", "lm358dr"])
    assert partselector.names_part("LM358", ["LM358DR"])
    assert partselector.names_part("RC0603 FR", ["RC0603  FR-0710KL"])
    assert partselector.names_part("63446", ["63446-1"])
    assert partselector.names_part("LM35", ["LM358", "LM35DZ"])
    assert not partselector.names_part("358DR", ["LM358DR"])
    assert not partselector.names_part("LM358DR", [])


@pytest.mark.parametrize(
    ("text", "mpns"),
    [
        # What the catalog's search for each text returns that begins with it.
        pytest.param("100423", ["1004239", "1004239-001"], id="company-number"),
        pytest.param("LM35", ["LM358", "LM358P"], id="shorter-part-number"),
        pytest.param("ATMEGA32", ["ATmega328P"], id="longer-number"),
    ],
)
def test_a_start_that_ends_inside_a_number_names_another_part(
    text: str, mpns: list[str]
) -> None:
    """Digits run on in the MPN make another number, so another part."""
    assert not partselector.names_part(text, mpns)


@pytest.mark.parametrize(
    ("text", "mpns"),
    [
        # MPNs the catalog's search for each text returns, from descriptions.
        pytest.param("X", ["XH-3A", "XC6206P332MR-G"], id="one-letter"),
        pytest.param("NC", ["NCE4953"], id="two-letters"),
        pytest.param("1", ["1N4148W"], id="one-digit"),
    ],
)
def test_a_text_too_short_to_search_mpns_names_only_a_whole_one(
    text: str, mpns: list[str]
) -> None:
    """Under three characters the search reads descriptions alone."""
    assert not partselector.names_part(text, mpns)
    assert partselector.names_part(text, [*mpns, text.lower()])


def test_a_text_two_sources_share_is_searched_once(
    catalog: Any, prefill: ModuleType
) -> None:
    """A PART NUMBER copied from the MPN, or a value equal to it, is not searched twice."""
    selector = _open(
        catalog,
        {"J1": MPN},
        (prefill.FieldPrefill("MPN", MPN), prefill.FieldPrefill("PART NUMBER", MPN)),
    )

    assert catalog.searches == [MPN]
    assert selector.keyword.GetValue() == MPN
    assert _note(selector) == f'No part is named by MPN "{MPN}".'


def test_a_value_searched_earlier_is_searched_again_after_a_later_miss(
    catalog: Any, prefill: ModuleType
) -> None:
    """The results shown are always the box's own search, not the last field's."""
    selector = _open(
        catalog,
        {"J1": MPN},
        (
            prefill.FieldPrefill("MPN", MPN),
            prefill.FieldPrefill("PART NUMBER", PART_NUMBER),
        ),
    )

    assert catalog.searches == [MPN, PART_NUMBER, MPN]
    assert selector.keyword.GetValue() == MPN
    assert _note(selector) == (
        f'No part is named by MPN "{MPN}" or PART NUMBER "{PART_NUMBER}".'
    )


def test_without_field_searches_the_selector_searches_once_as_before(
    catalog: Any,
) -> None:
    """Parts with no MPN or PART NUMBER open exactly as they always have."""
    catalog.found = {OWN: ["C2"]}

    selector = _open(catalog, {"U1": OWN, "U2": OWN})

    assert catalog.searches == [OWN]
    assert selector.keyword.GetValue() == OWN
    selector.prefill_note.Show.assert_not_called()


def test_without_a_catalog_the_field_searches_wait_for_one(
    catalog: Any, prefill: ModuleType
) -> None:
    """No search can fail before the catalog arrives, so no note names one."""
    catalog.available = False
    catalog.found = {MPN: ["C7950"], OWN: ["C2"]}

    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))

    assert catalog.searches == []
    assert selector.keyword.GetValue() == OWN
    assert _note(selector) == ""

    catalog.available = True
    selector.refresh_catalog()

    assert catalog.searches == [MPN]
    assert selector.keyword.GetValue() == MPN

    selector.refresh_catalog()

    assert catalog.searches == [MPN, MPN]
    assert selector.keyword.GetValue() == MPN


def test_a_keyword_typed_while_waiting_is_not_replaced(
    catalog: Any, prefill: ModuleType
) -> None:
    """Once the user has typed, the catalog's arrival searches what they typed."""
    catalog.available = False
    catalog.found = {MPN: ["C7950"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))
    selector.keyword.ChangeValue("NE5532")

    catalog.available = True
    selector.refresh_catalog()

    assert catalog.searches == ["NE5532"]
    assert selector.keyword.GetValue() == "NE5532"


def test_a_keyword_typed_back_to_the_parts_own_is_not_replaced(
    catalog: Any, prefill: ModuleType
) -> None:
    """An edit ends the wait even when it leaves the box as it opened, as Undo does."""
    catalog.available = False
    catalog.found = {MPN: ["C7950"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))
    _typed(selector, "NE5532")
    _typed(selector, OWN)

    catalog.available = True
    selector.refresh_catalog()

    assert catalog.searches == [OWN]
    assert selector.keyword.GetValue() == OWN


def test_an_edit_to_another_filter_leaves_the_field_searches_waiting(
    catalog: Any, prefill: ModuleType
) -> None:
    """The field searches replace only the box, so only an edit there ends the wait."""
    catalog.available = False
    catalog.found = {MPN: ["C7950"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))
    selector.search_dwell(SimpleNamespace(GetEventObject=lambda: selector.package))
    selector.search_dwell()

    catalog.available = True
    selector.refresh_catalog()

    assert catalog.searches == [MPN]
    assert selector.keyword.GetValue() == MPN


# An MPN field's text with an LCSC number's shape, the start of the C8051F020's
# MPN while the catalog lists another part as C8051.
NUMBER = "C8051"
NUMBER_OFFER = f"{NUMBER} is in the library but not in these results. Assign it"


def _number_named_by_mpn(catalog: Any) -> None:
    """Make NUMBER name the C8051F020 by MPN and another part by LCSC number."""
    catalog.found = {NUMBER: [("C1234567", "C8051F020")]}
    catalog.parent._catalog_get_part_details = lambda lcsc, **_kwargs: (
        {"type": "Extended", "stock": "120"} if lcsc == NUMBER else {}
    )


def _offer(selector: Any) -> str:
    """Return the typed-number button's label while it shows, or "" while hidden."""
    button = selector.typed_lcsc_button
    if not button.Show.call_args or not button.Show.call_args.args[0]:
        return ""
    return button.SetLabel.call_args.args[0]


@pytest.mark.parametrize(
    "route", ["open", "reopen", "catalog-arrives", "catalog-refresh", "next-search"]
)
def test_a_field_text_is_not_offered_as_an_lcsc_number(
    catalog: Any, prefill: ModuleType, route: str
) -> None:
    """C8051 names the C8051F020 listed, so the part listed as C8051 is not offered.

    The offer would assign another part than the row the search found.  A
    reopen finds the field's text again even after the box was edited, and
    neither a catalog nor a search with other filters edits the box.
    """
    _number_named_by_mpn(catalog)
    mpn = (prefill.FieldPrefill("MPN", NUMBER),)
    catalog.available = route != "catalog-arrives"
    if route == "reopen":
        selector = _open(catalog, {"U9": ""})
        _typed(selector, NUMBER)
        selector.search()
        assert _offer(selector) == NUMBER_OFFER
        selector.update_for({"U1": ""}, prefill=mpn)
    else:
        selector = _open(catalog, {"U1": ""}, mpn)
    if route in {"catalog-arrives", "catalog-refresh"}:
        catalog.available = True
        selector.refresh_catalog()
    elif route == "next-search":
        selector.search_dwell(SimpleNamespace(GetEventObject=lambda: selector.package))
        selector.search()

    assert catalog.searches[-1] == NUMBER
    assert selector.keyword.GetValue() == NUMBER
    assert _offer(selector) == ""


def test_an_edit_to_the_box_lets_its_number_be_offered(
    catalog: Any, prefill: ModuleType
) -> None:
    """Typed, even back to the field's text, the number is the user's to assign."""
    _number_named_by_mpn(catalog)
    selector = _open(catalog, {"U1": ""}, (prefill.FieldPrefill("MPN", NUMBER),))
    assert _offer(selector) == ""

    _typed(selector, "C805")
    _typed(selector, NUMBER)
    selector.search()

    assert _offer(selector) == NUMBER_OFFER


@pytest.mark.parametrize("route", ["open", "reopen"])
def test_a_field_text_the_value_shares_is_not_offered_as_an_lcsc_number(
    catalog: Any, prefill: ModuleType, route: str
) -> None:
    """A Value of C8051 on a footprint naming no package searches as the MPN does.

    The box opens on the MPN's match all the same, so the number is withheld.
    """
    _number_named_by_mpn(catalog)
    own = prefill.prefill_search("U1", NUMBER, "MyLib:Custom")
    assert own == NUMBER
    mpn = (prefill.FieldPrefill("MPN", NUMBER),)
    if route == "reopen":
        selector = _open(catalog, {"U9": ""})
        selector.update_for({"U1": own}, prefill=mpn)
    else:
        selector = _open(catalog, {"U1": own}, mpn)

    assert catalog.searches[-1] == NUMBER
    assert selector.keyword.GetValue() == NUMBER
    assert _offer(selector) == ""


def test_the_parts_own_search_is_offered_after_a_field_search_of_its_text_misses(
    catalog: Any, prefill: ModuleType
) -> None:
    """The box holds the parts' own search, offered as it always was, unsearched again."""
    catalog.found = {NUMBER: [("C1234567", "PIC16C8051")]}
    catalog.parent._catalog_get_part_details = lambda lcsc, **_kwargs: (
        {"type": "Extended", "stock": "120"} if lcsc == NUMBER else {}
    )
    own = prefill.prefill_search("U1", NUMBER, "MyLib:Custom")

    selector = _open(catalog, {"U1": own}, (prefill.FieldPrefill("MPN", NUMBER),))

    assert catalog.searches == [NUMBER]
    assert selector.keyword.GetValue() == NUMBER
    assert _note(selector) == f'No part is named by MPN "{NUMBER}".'
    assert _offer(selector) == NUMBER_OFFER


def test_retargeting_replaces_the_note_with_the_new_parts_own(
    catalog: Any, prefill: ModuleType
) -> None:
    """A note about the last parts' MPN goes when the selector moves on."""
    catalog.found = {OWN: ["C2"], "10kΩ 0603": ["C25804"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))
    assert _note(selector) == f'No part is named by MPN "{MPN}".'
    selector.Layout.reset_mock()

    selector.update_for({"R1": "10kΩ 0603"})

    assert catalog.searches == [MPN, OWN, "10kΩ 0603"]
    assert selector.keyword.GetValue() == "10kΩ 0603"
    assert _note(selector) == ""
    selector.Layout.assert_called()


def test_a_retarget_whose_search_fails_takes_the_note_down(
    catalog: Any, prefill: ModuleType
) -> None:
    """A note about the parts the selector has left goes even when it can't search."""
    catalog.found = {OWN: ["C2"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))
    assert _note(selector) == f'No part is named by MPN "{MPN}".'

    def locked(_parameters: dict[str, Any]) -> list[tuple[str, ...]]:
        raise RuntimeError("catalog locked")

    catalog.parent.library.search = locked

    with pytest.raises(RuntimeError, match="catalog locked"):
        selector.update_for(
            {"R1": "10kΩ 0603"},
            prefill=(prefill.FieldPrefill("MPN", "RC0603FR-0710KL"),),
        )

    assert _note(selector) == ""


def test_a_failed_search_leaves_no_rejected_parts_to_pick(
    catalog: Any, prefill: ModuleType
) -> None:
    """Parts an earlier field search found without naming are not left selectable."""
    catalog.found = {OWN: ["C2"]}
    selector = _open(catalog, {"U1": OWN})
    unnamed = [("C1", "XLM358DR")]

    def locked_after_mpn(parameters: dict[str, Any]) -> list[tuple[str, ...]]:
        if parameters["keyword"] != MPN:
            raise RuntimeError("catalog locked")
        catalog.found[MPN] = unnamed
        return search(parameters)

    search = catalog.parent.library.search
    catalog.parent.library.search = locked_after_mpn

    with pytest.raises(RuntimeError, match="catalog locked"):
        selector.update_for(
            {"U1": OWN},
            prefill=(
                prefill.FieldPrefill("MPN", MPN),
                prefill.FieldPrefill("PART NUMBER", PART_NUMBER),
            ),
        )

    assert selector.keyword.GetValue() == PART_NUMBER
    shown = [
        name
        for name, *_ in selector.part_list_model.method_calls
        if name in {"ReplaceAll", "RemoveAll"}
    ]
    assert shown[-2:] == ["ReplaceAll", "RemoveAll"]
    assert _count(selector) == "Search failed."
    assert _note(selector) == ""


def test_a_failed_search_takes_down_the_note_on_the_searches_before_it(
    catalog: Any, prefill: ModuleType
) -> None:
    """The parts' own search fails after an MPN miss, and the note goes with its parts."""
    catalog.found = {OWN: ["C2"], MPN: [("C1", "XLM358DR")]}
    selector = _open(catalog, {"U1": OWN})

    def locked_after_mpn(parameters: dict[str, Any]) -> list[tuple[str, ...]]:
        if parameters["keyword"] != MPN:
            raise RuntimeError("catalog locked")
        return search(parameters)

    search = catalog.parent.library.search
    catalog.parent.library.search = locked_after_mpn

    with pytest.raises(RuntimeError, match="catalog locked"):
        selector.update_for({"U1": OWN}, prefill=(prefill.FieldPrefill("MPN", MPN),))

    assert catalog.searches == [OWN, MPN]
    assert selector.keyword.GetValue() == OWN
    assert selector.part_list_model.method_calls[-1][0] == "RemoveAll"
    assert _note(selector) == ""
    assert _count(selector) == "Search failed."


def test_the_next_search_takes_the_note_down(catalog: Any, prefill: ModuleType) -> None:
    """Typing, a filter or a sort searches again, and the note no longer fits it."""
    catalog.found = {OWN: ["C2"], MPN: ["C7950"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", "LM358DT"),))
    assert _note(selector) == 'No part is named by MPN "LM358DT".'
    selector.Layout.reset_mock()
    selector.keyword.ChangeValue(MPN)

    assert [row[partselector._LCSC_FIELD] for row in selector.search()] == ["C7950"]

    assert _note(selector) == ""
    selector.Layout.assert_called()


@pytest.mark.parametrize("available", [True, False], ids=["catalog", "no-catalog"])
def test_a_catalog_refresh_takes_the_note_down(
    catalog: Any, prefill: ModuleType, available: bool
) -> None:
    """A new catalog, or none, is not what the opening searches looked in."""
    catalog.found = {OWN: ["C2"]}
    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))
    assert _note(selector) == f'No part is named by MPN "{MPN}".'
    catalog.available = available

    selector.refresh_catalog()

    assert _note(selector) == ""
    assert catalog.searches == [MPN, OWN] + ([OWN] if available else [])


@pytest.mark.parametrize(
    ("luminance", "amber"),
    [(0.9, (128, 52, 0)), (0.1, (255, 211, 102))],
    ids=["light", "dark"],
)
def test_the_note_is_the_stock_warnings_amber_for_the_theme(
    catalog: Any, prefill: ModuleType, luminance: float, amber: tuple[int, ...]
) -> None:
    """The note takes the amber the parts list marks stock concerns with."""
    catalog.luminance = luminance

    selector = _open(catalog, {"U1": OWN}, (prefill.FieldPrefill("MPN", MPN),))

    selector.prefill_note.SetForegroundColour.assert_called_once_with(amber)
    assert _note(selector) == f'No part is named by MPN "{MPN}".'


def test_the_note_names_every_search_that_found_nothing(prefill: ModuleType) -> None:
    """Values are quoted, so one with spaces reads as one value."""
    assert partselector.prefill_note(()) == ""
    assert (
        partselector.prefill_note([prefill.FieldPrefill("MPN", "PAD")])
        == 'No part is named by MPN "PAD".'
    )
    assert (
        partselector.prefill_note(
            [
                prefill.FieldPrefill("MPN", "LM358 DR"),
                prefill.FieldPrefill("PART NUMBER", PART_NUMBER),
            ]
        )
        == f'No part is named by MPN "LM358 DR" or PART NUMBER "{PART_NUMBER}".'
    )
