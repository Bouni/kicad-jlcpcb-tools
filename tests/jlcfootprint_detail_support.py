"""What the footprint check knows of one part, made from EasyEDA's recorded answers."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import tempfile
from typing import Optional

from jlcfootprint.cache import Cache
from jlcfootprint.controller import FootprintCheck
from jlcfootprint.detail import PartDetail
from jlcfootprint.easyeda_parse import ComponentRecord
from jlcfootprint.geometry import pad_box_centre
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.report import CplPlacement, Rule
from jlcfootprint.verdicts import VerdictStore

from .jlcfootprint_fetch_support import Clock, FakeClient, unthreaded


def look_closer(
    folder: Path,
    part: BoardPart,
    record: Optional[ComponentRecord] = None,
    *,
    others: Sequence[BoardPart] = (),
    turn: Optional[int] = None,
    note: str = "",
    rule: Optional[Rule] = None,
    rules_known: bool = True,
    exact_origin: bool = False,
    kicad_angle: float = 0.0,
) -> PartDetail:
    """Return a part's details; without ``record`` its data has not arrived.

    Each call starts afresh in ``folder``: no cache, no overrides.  A record is found
    by its own number, which has to be the part's.

    ``turn`` and ``note`` are the user's own, ``rule`` is the correction rule that
    matches the part, and ``others`` are on the board with it.
    """
    assert record is None or record.lcsc == part.lcsc
    own = Path(tempfile.mkdtemp(dir=folder))
    check = unthreaded(
        FootprintCheck,
        Cache(str(own / "cache.db")),
        VerdictStore(str(own / "project.db")),
        lambda _references: None,
        client=FakeClient(),
        clock=Clock(),
    )
    if record is not None:
        check.cache.store(record, 1000)
    check.refresh([part, *others])
    if turn is not None:
        check.set_override(part, turn, note)
    checked = check.checked(part)
    return PartDetail(
        part,
        CplPlacement.of(checked, exact_origin and checked.origin is not None, rule),
        kicad_angle,
        pad_box_centre(list(part.pads)) or (0.0, 0.0),
        True,
        check.sharing(part),
        rules_known,
        check.compare(part),
    )
