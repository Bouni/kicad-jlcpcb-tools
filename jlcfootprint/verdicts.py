"""Per-project verdict store: table ``footprint_verdict`` in ``project.db``.

A verdict is keyed on the part and the footprint, ``(lcsc, footprint_hash)``, where
the hash is ``verdict_key``: the KiCad pad geometry plus the pin functions.
Editing a footprint's pads or swapping its pin functions orphans its verdict and
its override together, by design.  Stdlib only; every method opens its own
connection, so the worker thread may write while the main thread reads.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, fields, replace
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Optional

from .fit import signal_name
from .geometry import Pad, pad_hash
from .polarity import is_no_function, normalise_function
from .resolver import APPLIED_STATUSES, Verdict

CONNECT_TIMEOUT_S = 5.0


def verdict_key(pads: Sequence[Pad]) -> str:
    """Return the key a verdict is stored under: the pad geometry plus the pin functions.

    Two footprints with the same pads but swapped K/A functions need opposite
    rotations (the corner-case board's D4 and D5 share C81598 on D_SOD-123), so the
    functions are part of the key even though ``pad_hash`` leaves them out.  Each
    function is keyed by the resolver's three readings of it: the polarity token
    (``polarity.normalise_function``: ``K_1`` reads ``K``, ``+_2`` reads ``+`` on
    any pad), the whole signal name it pairs pads by (``fit.signal_name``:
    ``DATA_IN`` and ``DATA_OUT`` stay apart, where the token reads both as
    ``DATA``), and whether it names a pin at all (``polarity.is_no_function``: a
    name without letters such as ``1`` does, so beside ``K`` it is no diode).
    Footprints that any reading tells apart can resolve differently, so they key
    apart.  Without any pin function the key is the pad hash itself, so a plain
    footprint on the top and on the bottom share one verdict.
    """
    readings = (
        (
            pad.number,
            normalise_function(pad.pin_function),
            signal_name(pad.pin_function, pad.number),
            not is_no_function(pad.pin_function),
        )
        for pad in pads
    )
    functions = sorted(reading for reading in readings if any(reading[1:]))
    if not functions:
        return pad_hash(pads)
    payload = json.dumps([pad_hash(pads), functions]).encode("utf-8")
    return hashlib.blake2b(payload, digest_size=8).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS footprint_verdict (
  lcsc              TEXT NOT NULL,
  footprint_hash    TEXT NOT NULL,
  footprint_name    TEXT,
  puuid             TEXT,
  status            TEXT NOT NULL,
  fit               TEXT,
  rotation          INTEGER,
  method            TEXT,
  confidence        TEXT,
  name_rotation     INTEGER,
  polarity_light    TEXT,
  pad_count_kicad   INTEGER,
  pad_count_jlc     INTEGER,
  overlap_min       REAL,
  overlap_mean      REAL,
  angular_rms       REAL,
  residual_mm       REAL,
  body_excess_mm    REAL,
  origin_dx_mm      REAL,
  origin_dy_mm      REAL,
  override_rotation INTEGER,
  override_note     TEXT,
  notes             TEXT,
  resolved_at       INTEGER,
  PRIMARY KEY (lcsc, footprint_hash)
);
"""

# What the check says of a part it has no verdict for yet: its data has not
# arrived, or could not be had, with the reason in ``notes``.  The only row stored
# without a verdict is PENDING: it keeps the override of such a part.
PENDING = "pending"
FAILED = "failed"


@dataclass(frozen=True)
class StoredVerdict:
    """One row of ``footprint_verdict``, or the state of a part still without a verdict."""

    lcsc: str
    footprint_hash: str
    footprint_name: Optional[str] = None
    puuid: Optional[str] = None
    status: str = PENDING
    fit: Optional[str] = None
    rotation: Optional[int] = None
    method: Optional[str] = None
    confidence: Optional[str] = None
    name_rotation: Optional[int] = None
    polarity_light: Optional[str] = None
    pad_count_kicad: Optional[int] = None
    pad_count_jlc: Optional[int] = None
    overlap_min: Optional[float] = None
    overlap_mean: Optional[float] = None
    angular_rms: Optional[float] = None
    residual_mm: Optional[float] = None
    # How far the JLC body overhangs the KiCad courtyard, in mm.
    body_excess_mm: Optional[float] = None
    # JLC's package origin in the KiCad footprint frame, NULL without one.
    origin_dx_mm: Optional[float] = None
    origin_dy_mm: Optional[float] = None
    override_rotation: Optional[int] = None
    override_note: Optional[str] = None
    notes: Optional[str] = None
    resolved_at: Optional[int] = None

    @property
    def source(self) -> str:
        """Return where the emitted rotation comes from: ``override`` or ``derived``, or ``raw`` for none."""
        if self.override_rotation is not None:
            return "override"
        if self.rotation is not None and self.status in APPLIED_STATUSES:
            return "derived"
        return "raw"

    @property
    def emitted_rotation(self) -> Optional[int]:
        """Return the correction the CPL applies: the override, else a green or yellow rotation.

        None leaves the part to the correction rules.
        """
        if self.override_rotation is not None:
            return self.override_rotation
        if self.source == "derived":
            return self.rotation
        return None

    @property
    def origin(self) -> Optional[tuple[float, float]]:
        """Return the package origin the CPL may place this part at, or None.

        Only a green or yellow verdict has one.  It belongs to the derived rotation:
        with an override that turns the part differently the pads would miss, so
        such a part is placed by the middle of its pads.
        """
        if self.status not in APPLIED_STATUSES:
            return None
        if self.override_rotation not in (None, self.rotation):
            return None
        if self.origin_dx_mm is None or self.origin_dy_mm is None:
            return None
        return (self.origin_dx_mm, self.origin_dy_mm)

    @property
    def display_text(self) -> Optional[str]:
        """Return the emitted rotation as text, None for none.

        A derived green rotation reads "180°", a yellow one "90° !" and an override
        "270° set".  A part still waiting for its verdict reads "pending".
        """
        if self.override_rotation is not None:
            return f"{self.override_rotation}° set"
        if self.source == "derived":
            return (
                f"{self.rotation}° !"
                if self.status == "yellow"
                else f"{self.rotation}°"
            )
        return PENDING if self.status == PENDING else None


_COLUMNS = tuple(field.name for field in fields(StoredVerdict))


class VerdictStore:
    """The ``footprint_verdict`` table in one project's ``project.db``."""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as con, con:
            con.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        """Open a connection with row access by name."""
        con = sqlite3.connect(self.db_path, timeout=CONNECT_TIMEOUT_S)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def _from_row(row: sqlite3.Row) -> StoredVerdict:
        return StoredVerdict(**{column: row[column] for column in _COLUMNS})

    def get(self, lcsc: str, footprint_hash: str) -> Optional[StoredVerdict]:
        """Return the stored verdict for one part on one pad geometry, or None."""
        with closing(self.connect()) as con:
            return self._read(con, lcsc, footprint_hash)

    def _read(
        self, con: sqlite3.Connection, lcsc: str, footprint_hash: str
    ) -> Optional[StoredVerdict]:
        row = con.execute(
            "SELECT * FROM footprint_verdict WHERE lcsc = ? AND footprint_hash = ?",
            (lcsc, footprint_hash),
        ).fetchone()
        return None if row is None else self._from_row(row)

    def all(self) -> list[StoredVerdict]:
        """Return every stored verdict."""
        with closing(self.connect()) as con:
            rows = con.execute(
                "SELECT * FROM footprint_verdict ORDER BY lcsc, footprint_hash"
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def save(
        self,
        lcsc: str,
        footprint_hash: str,
        footprint_name: str,
        puuid: str,
        verdict: Verdict,
        now: Optional[float] = None,
    ) -> StoredVerdict:
        """Store a resolver verdict, keeping any override already on the row, and return the row.

        A verdict equal to the row's leaves the row alone, its time included, so
        judging a whole board again writes only what changed.

        The origin columns follow the verdict's own rule: a green or yellow verdict
        writes JLC's package origin, everything else writes NULL, so a part that
        stops fitting loses the origin the CPL would have used.
        """
        origin = verdict.origin
        stored = StoredVerdict(
            lcsc=lcsc,
            footprint_hash=footprint_hash,
            footprint_name=footprint_name,
            puuid=puuid or None,
            status=verdict.status,
            fit=verdict.fit,
            rotation=verdict.rotation,
            method=verdict.method,
            confidence=verdict.confidence,
            name_rotation=verdict.name_rotation,
            polarity_light=verdict.polarity_light,
            pad_count_kicad=verdict.pad_count_kicad,
            pad_count_jlc=verdict.pad_count_jlc,
            overlap_min=verdict.overlap_min,
            overlap_mean=verdict.overlap_mean,
            angular_rms=verdict.angular_rms,
            residual_mm=verdict.residual_mm,
            body_excess_mm=verdict.body_excess_mm,
            origin_dx_mm=origin[0] if origin is not None else None,
            origin_dy_mm=origin[1] if origin is not None else None,
            notes=verdict.note_text or None,
            resolved_at=int(time.time() if now is None else now),
        )
        kept = ("override_rotation", "override_note")
        columns = [column for column in _COLUMNS if column not in kept]
        updates = ",".join(f"{column} = excluded.{column}" for column in columns[2:])
        with closing(self.connect()) as con, con:
            held = self._read(con, lcsc, footprint_hash)
            if held is not None:
                stored = replace(
                    stored, **{column: getattr(held, column) for column in kept}
                )
                if replace(stored, resolved_at=held.resolved_at) == held:
                    return held
            con.execute(
                f"INSERT INTO footprint_verdict ({','.join(columns)})"
                f" VALUES ({','.join('?' for _ in columns)})"
                f" ON CONFLICT(lcsc, footprint_hash) DO UPDATE SET {updates}",
                tuple(getattr(stored, column) for column in columns),
            )
        return stored

    def set_override(
        self,
        lcsc: str,
        footprint_hash: str,
        rotation: Optional[int],
        note: str = "",
        *,
        footprint_name: str = "",
    ) -> None:
        """Set the user's rotation for a part on a footprint, or clear it with None.

        A part without a verdict gets a row that has only the override and waits
        for the rest, so the user need not wait for EasyEDA to settle a part.
        """
        key = (lcsc, footprint_hash)
        with closing(self.connect()) as con, con:
            if rotation is None:
                con.execute(
                    "UPDATE footprint_verdict SET override_rotation = NULL,"
                    " override_note = NULL WHERE lcsc = ? AND footprint_hash = ?",
                    key,
                )
                return
            con.execute(
                "INSERT INTO footprint_verdict (lcsc, footprint_hash, footprint_name,"
                " status, override_rotation, override_note) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(lcsc, footprint_hash) DO UPDATE SET"
                " override_rotation = excluded.override_rotation,"
                " override_note = excluded.override_note",
                (*key, footprint_name, PENDING, rotation, note or None),
            )

    def delete(self, lcsc: str, footprint_hash: str) -> None:
        """Drop one verdict row outright, its override included."""
        with closing(self.connect()) as con, con:
            con.execute(
                "DELETE FROM footprint_verdict WHERE lcsc = ? AND footprint_hash = ?",
                (lcsc, footprint_hash),
            )
