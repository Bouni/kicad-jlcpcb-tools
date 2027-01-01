"""Prove source-reader reuse against a disposable real KiCad 10 fixture.

This focused probe reports what reading the board, building a snapshot and a
complete reader cost separately. Every warm read still reads the board afresh.
Run with workflow-owned native bindings under Xvfb, outside the PCB editor.
"""

import argparse
from collections.abc import Callable
import json
from pathlib import Path
import sys
import time
import traceback
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def measure_reads(
    read: Callable[[], Any], verify: Callable[[Any], None], *, samples: int
) -> dict[str, Any]:
    """Time every actual read and verify its result outside the measured span."""
    if type(samples) is not int or not 1 <= samples <= 1000:
        raise ValueError("The number of samples must be between 1 and 1000.")
    durations = []
    for _ in range(samples):
        started = time.perf_counter()
        value = read()
        durations.append(time.perf_counter() - started)
        verify(value)
    total = sum(durations)
    return {
        "calls": samples,
        "seconds": total,
        "mean_seconds": total / samples,
        "min_seconds": min(durations),
        "max_seconds": max(durations),
    }


def profile_components(
    targets: tuple[tuple[Any, str, str], ...],
    read: Callable[[], Any],
    verify: Callable[[Any], None],
    *,
    samples: int,
) -> dict[str, Any]:
    """Collect separate diagnostic samples after all unwrapped primary timings."""
    from scripts.native_impedance_workflow import record_call_timings

    components: dict[str, Any] = {}
    with record_call_timings(components, targets):
        total = measure_reads(read, verify, samples=samples)
    return {
        "diagnostic_only": True,
        "total": total,
        "components": components,
        "accounting": (
            "Extra diagnostic samples only; primary timings remain unwrapped. "
            "Component wall times are inclusive and may overlap, so they do not "
            "add up to the total, which also has the instrumentation's own cost."
        ),
    }


def probe(output: Path, samples: int = 65) -> int:
    """Own native resources and record failures without touching source fixtures."""
    from scripts.linux_native_impedance_smoke import (
        claim_output,
        configure_palette,
        loaded_fixture,
        native_runtime,
        require,
        write_json,
    )

    if type(samples) is not int or not 1 <= samples <= 1000:
        raise ValueError("The number of samples must be between 1 and 1000.")
    output = claim_output(output)
    started = time.perf_counter()
    record: dict[str, Any] = {"status": "FAIL", "samples": samples}
    app = None
    reader = None
    try:
        configure_palette(output, False)
        pcbnew, _wx, app, versions = native_runtime()
        record["runtime"] = versions
        from impedance import board_snapshot
        from impedance.source_reader import SourceSnapshotReader
        from scripts.native_impedance_workflow import snapshot_targets
        from tests.impedance_snapshot_support import read_board

        with loaded_fixture("usb-differential-90-ohm", output, pcbnew) as (
            _case,
            board,
            _path,
        ):
            reader = SourceSnapshotReader()

            def acquire(_guard: Any = None) -> Any:
                return read_board(board, pcbnew)

            def read() -> Any:
                return reader.read(acquire)

            source = acquire()
            reference = board_snapshot.build_snapshot(source)

            def equal_reference(value: Any) -> None:
                require(value == reference, "Native snapshot changed during probe")

            record["board_read"] = measure_reads(
                acquire,
                lambda value: require(
                    value == source, "The board's facts are unstable"
                ),
                samples=samples,
            )
            record["snapshot_build"] = measure_reads(
                lambda: board_snapshot.build_snapshot(source),
                equal_reference,
                samples=min(samples, 5),
            )
            record["cold_reader"] = measure_reads(read, equal_reference, samples=1)
            owned = read()

            def equal_owned(value: Any) -> None:
                equal_reference(value)
                require(value is owned, "Unchanged source did not reuse its snapshot")

            record["warm_reader"] = measure_reads(read, equal_owned, samples=samples)
            track = next(iter(board.GetTracks()))
            width = track.GetWidth()
            try:
                track.SetWidth(width + 1)
                changed = read()
                require(changed != reference, "Raw setter left a stale snapshot")
                require(
                    changed == board_snapshot.build_snapshot(acquire()),
                    "Changed reader differs from uncached source",
                )
            finally:
                track.SetWidth(width)
                del track
            equal_reference(read())
            record["features"] = len(reference.copper_features)
            record["traces"] = len(reference.traces)
            record["fresh_checks_preserved"] = True
            record["diagnostic_components"] = profile_components(
                snapshot_targets(board_snapshot),
                read,
                equal_reference,
                samples=min(samples, 5),
            )
            reader.close()
            reader = None
            board = None
        record["status"] = "PASS"
    except BaseException as error:
        record["error"] = str(error)
        record["traceback"] = traceback.format_exc()
        sys.stderr.write(record["traceback"] + "\n")
    finally:
        try:
            if reader is not None:
                reader.close()
            if app is not None:
                app.Destroy()
        except BaseException as error:
            record["status"] = "FAIL"
            record["cleanup_error"] = str(error)
        record["seconds"] = time.perf_counter() - started
        write_json(output / "result.json", record)
    sys.stdout.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return int(record["status"] != "PASS")


def main(argv: Optional[list[str]] = None) -> int:
    """Run only the explicit native source probe."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=65)
    args = parser.parse_args(argv)
    try:
        return probe(args.output, args.samples)
    except (OSError, ValueError) as error:
        sys.stderr.write(str(error) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
