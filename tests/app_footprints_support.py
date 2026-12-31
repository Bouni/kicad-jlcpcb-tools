"""A session whose JLC footprint check runs on recorded answers, without a thread."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jlcfootprint.kicad_adapter import BoardPart

from .app_support import app
from .jlcfootprint_fetch_support import Clock, recorded_client, unthreaded

__all__ = ["app"]


def on_board(app: SimpleNamespace, part: BoardPart, **options: Any) -> Any:
    """Return a footprint record that reads as this part, on the top side and not turned.

    Its key is the part's, unless a ``uuid`` is given.
    """
    assert not {"orientation_deg", "side"} & set(options), "the pads would not follow"
    options.setdefault("uuid", part.key)
    x, y = options.get("position_nm", (0, 0))
    pads = [
        app.fake.pad(
            number=pad.number,
            position_nm=(x + round(pad.x * 1e6), y + round(pad.y * 1e6)),
            size_nm=(round(pad.width * 1e6), round(pad.height * 1e6)),
            pin_function=pad.pin_function,
        )
        for pad in part.pads
    ]
    return app.fake.component(
        part.reference,
        footprint=part.footprint_name,
        fields={"LCSC": part.lcsc} if part.lcsc else {},
        pads=pads,
        **options,
    )


@pytest.fixture
def checking(
    app: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """Open sessions with the check turned on; ``checks`` lists each one started.

    ``answer()`` serves the requests the last check has queued.
    """
    module = app.load("app.footprints")
    real = module.FootprintCheck
    made = SimpleNamespace(
        app=app,
        module=module,
        real=real,
        client=recorded_client(),
        clock=Clock(),
        checks=[],
        folder=tmp_path,
    )

    def open_check(cache: Any, verdicts: Any, on_change: Any, *, buckets: Any) -> Any:
        assert buckets is module._BUCKETS
        check = unthreaded(
            real, cache, verdicts, on_change, client=made.client, clock=made.clock
        )
        made.checks.append(check)
        return check

    monkeypatch.setattr(module, "FootprintCheck", open_check)

    def session(*parts: Any, enabled: bool = True, **options: Any) -> Any:
        catalog = app.Catalog()
        catalog.folder = str(tmp_path)
        return app.session(
            *parts,
            catalog=catalog,
            settings={"jlcfootprint": {"enabled": enabled}},
            **options,
        )

    made.session = session
    made.part = lambda part, **options: on_board(app, part, **options)
    made.answer = lambda: made.checks[-1].worker.run_pending()
    yield made
