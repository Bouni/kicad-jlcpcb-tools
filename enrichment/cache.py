"""Keep supplier assembly facts per LCSC code in the shared global database.

JLC's component API is the only source of a part's assembly process and of
whether it is Standard-only, and looking a code up takes about a second. The
facts therefore persist in ``global.db`` beside corrections and part
preferences, so a board opened before shows them at once. Saved facts are
fetched again in the background once they are old, because JLC occasionally
reclassifies parts; the saved values stay in use until new ones arrive.
"""

import contextlib
import logging
import sqlite3
import time
from typing import Optional

from ..bom_estimation.assembly_mode import (
    classify_component_product_type,
    quantity_rule,
)
from ..lcsc import normalize_lcsc

TABLE = "lcsc_assembly_metadata"
REFRESH_AFTER_S = 30 * 24 * 3600
# Writes run on the UI thread and a skipped one only costs a refetch, so a lock
# held by another program is waited on only briefly.
BUSY_TIMEOUT_S = 0.25

_CREATE = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} ("
    "lcsc TEXT PRIMARY KEY, "
    "assembly_process TEXT NOT NULL DEFAULT '', "
    "component_product_type INTEGER, "
    "fetched_at REAL NOT NULL, "
    "least_number INTEGER, "
    "loss_number INTEGER, "
    "rules_fetched_at REAL)"
)
# Columns an older build's table lacks, added in place when the cache opens.
_ADDED_COLUMNS = (
    ("least_number", "INTEGER"),
    ("loss_number", "INTEGER"),
    ("rules_fetched_at", "REAL"),
)
# A result lacking one fact keeps the saved value, so two plugin windows that
# write the same code cannot erase each other's facts. Only a result carrying
# all four facts renews the row's age; a partial one leaves the fact it lacked
# due. Older builds write only the first four columns and leave the rest alone,
# so their refresh renews ``fetched_at`` but not ``rules_fetched_at``, and the
# rules they did not fetch stay due.
_UPSERT = (
    f"INSERT INTO {TABLE} "
    "(lcsc, assembly_process, component_product_type, fetched_at, "
    "least_number, loss_number, rules_fetched_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(lcsc) DO UPDATE SET "
    "assembly_process = CASE WHEN excluded.assembly_process != '' "
    f"THEN excluded.assembly_process ELSE {TABLE}.assembly_process END, "
    "component_product_type = COALESCE("
    f"excluded.component_product_type, {TABLE}.component_product_type), "
    f"least_number = COALESCE(excluded.least_number, {TABLE}.least_number), "
    f"loss_number = COALESCE(excluded.loss_number, {TABLE}.loss_number), "
    "fetched_at = CASE WHEN excluded.assembly_process != '' "
    "AND excluded.component_product_type IS NOT NULL "
    "AND excluded.least_number IS NOT NULL "
    "AND excluded.loss_number IS NOT NULL "
    f"THEN excluded.fetched_at ELSE {TABLE}.fetched_at END, "
    "rules_fetched_at = CASE WHEN excluded.assembly_process != '' "
    "AND excluded.component_product_type IS NOT NULL "
    "AND excluded.least_number IS NOT NULL "
    "AND excluded.loss_number IS NOT NULL "
    f"THEN excluded.rules_fetched_at ELSE {TABLE}.rules_fetched_at END"
)


def _columns(con: sqlite3.Connection) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({TABLE})")}


def _widen_table(con: sqlite3.Connection) -> None:
    """Add the columns an older build's table lacks."""
    present = _columns(con)
    for column, kind in _ADDED_COLUMNS:
        if column in present:
            continue
        try:
            con.execute(f"ALTER TABLE {TABLE} ADD COLUMN {column} {kind}")
        except sqlite3.OperationalError as error:
            # Another plugin window widened the table between the check and here.
            if "duplicate column name" not in str(error):
                raise


def _ensure_table(con: sqlite3.Connection) -> None:
    """Create the table, or widen one an older build created."""
    con.execute(_CREATE)
    _widen_table(con)


class AssemblyMetadataCache:
    """Serve assembly facts from memory and write each new fact through to disk.

    Without a path the facts last only as long as this object. A database
    problem is logged once per instance and never reaches the caller: the facts
    stay in memory, and later writes still try the database.
    """

    def __init__(
        self, path: Optional[str], logger: Optional[logging.Logger] = None
    ) -> None:
        self._path = path
        self._logger = logger if logger is not None else logging.getLogger(__name__)
        self._warned = False
        # Normalised LCSC -> (assembly process, product type, time fetched,
        # minimum order quantity, attrition per side, time the rules were
        # fetched).
        self._facts: dict[
            str,
            tuple[
                str, Optional[int], float, Optional[int], Optional[int], Optional[float]
            ],
        ] = {}
        if path:
            self._load(path)

    @property
    def path(self) -> Optional[str]:
        """Return the database the facts are saved in, or None for memory only."""
        return self._path

    def get(self, lcsc: str) -> tuple[str, Optional[int]]:
        """Return the assembly process and product type, empty when unknown."""
        process, product_type, *_rest = self._facts.get(
            normalize_lcsc(lcsc), ("", None, 0.0, None, None, None)
        )
        return process, product_type

    def quantity_rules(self, lcsc: str) -> tuple[Optional[int], Optional[int]]:
        """Return the minimum order quantity and attrition per side, if known."""
        _process, _type, _fetched_at, least, loss, _rules_at = self._facts.get(
            normalize_lcsc(lcsc), ("", None, 0.0, None, None, None)
        )
        return least, loss

    def merge(
        self,
        lcsc: str,
        assembly_process: object,
        component_product_type: object,
        *,
        least_number: object = None,
        loss_number: object = None,
    ) -> None:
        """Record the facts a lookup returned, keeping saved ones it lacks.

        A lookup that failed returns the same empty result as a part JLC has not
        classified, so a result without any fact changes nothing. Only a
        result carrying all four renews their age. A minimum or attrition count
        that is not a non-negative integer counts as absent.
        """
        code = normalize_lcsc(lcsc)
        process = str(assembly_process or "").strip()
        classification = classify_component_product_type(component_product_type)
        product_type = None if classification is None else int(classification)
        least = quantity_rule(least_number)
        loss = quantity_rule(loss_number)
        if not code or (
            not process and product_type is None and least is None and loss is None
        ):
            return
        now = time.time()
        saved = self._facts.get(code)
        if saved is None:
            self._facts[code] = (process, product_type, now, least, loss, now)
        else:
            (
                saved_process,
                saved_type,
                saved_at,
                saved_least,
                saved_loss,
                saved_rules_at,
            ) = saved
            complete = (
                bool(process)
                and product_type is not None
                and least is not None
                and loss is not None
            )
            self._facts[code] = (
                process or saved_process,
                saved_type if product_type is None else product_type,
                now if complete else saved_at,
                saved_least if least is None else least,
                saved_loss if loss is None else loss,
                now if complete else saved_rules_at,
            )
        self._write(code, process, product_type, now, least, loss)

    def needs_fetch(self, lcsc: str, now: Optional[float] = None) -> bool:
        """Report whether a code lacks a fact or its facts are due a refresh."""
        facts = self._facts.get(normalize_lcsc(lcsc))
        if facts is None:
            return True
        process, product_type, fetched_at, least, loss, rules_at = facts
        if (
            not process
            or product_type is None
            or least is None
            or loss is None
            or rules_at is None
        ):
            return True
        current = time.time() if now is None else now
        # A fetch time in the future means the clock moved; refresh rather than
        # trust the saved facts for however long the clock was off.
        return not all(
            0 <= current - stamp < REFRESH_AFTER_S for stamp in (fetched_at, rules_at)
        )

    @staticmethod
    def _connect(path: str) -> sqlite3.Connection:
        return sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)

    def _load(self, path: str) -> None:
        try:
            with contextlib.closing(self._connect(path)) as con, con:
                # A table that cannot be widened (read-only file, lock held by
                # another window) still serves the facts it has.
                try:
                    _ensure_table(con)
                except sqlite3.Error as error:
                    self._warn(error)
                present = _columns(con)
                added = ", ".join(
                    column if column in present else "NULL"
                    for column, _kind in _ADDED_COLUMNS
                )
                rows = con.execute(
                    "SELECT lcsc, assembly_process, component_product_type, "
                    f"fetched_at, {added} FROM {TABLE}"
                ).fetchall()
        except (sqlite3.Error, OSError) as error:
            self._warn(error)
            return
        for lcsc, process, product_type, fetched_at, least, loss, rules_at in rows:
            code = normalize_lcsc(lcsc)
            if not code or not isinstance(fetched_at, (int, float)):
                continue
            classification = classify_component_product_type(product_type)
            self._facts[code] = (
                str(process or "").strip(),
                None if classification is None else int(classification),
                float(fetched_at),
                quantity_rule(least),
                quantity_rule(loss),
                float(rules_at) if isinstance(rules_at, (int, float)) else None,
            )

    def _write(
        self,
        code: str,
        process: str,
        product_type: Optional[int],
        fetched_at: float,
        least_number: Optional[int],
        loss_number: Optional[int],
    ) -> None:
        path = self._path
        if not path:
            return
        try:
            with contextlib.closing(self._connect(path)) as con, con:
                # The table may be missing when loading failed earlier.
                _ensure_table(con)
                con.execute(
                    _UPSERT,
                    (
                        code,
                        process,
                        product_type,
                        fetched_at,
                        least_number,
                        loss_number,
                        fetched_at,
                    ),
                )
        except (sqlite3.Error, OSError) as error:
            self._warn(error)

    def _warn(self, error: BaseException) -> None:
        if self._warned:
            return
        self._warned = True
        self._logger.warning(
            "Supplier assembly data cannot be saved in %s and will be fetched "
            "again next time: %s",
            self._path,
            error,
        )
