"""Generate JLCPCB production files or download a parts catalog without a window."""

import argparse
from collections.abc import Sequence
import json
import logging
from pathlib import Path
import sys
import traceback
from types import ModuleType
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parent
_SWITCHES = {
    "order_number": "Check for a single order or serial number marker",
    "force_drc": "Run error-level DRC, which also fills zones",
    "fill_zones": "Refill the copper zones before generation",
    "plot_values": "Plot footprint values",
    "plot_references": "Plot footprint references",
    "subtract_mask_from_silk": "Clip silkscreen to solder mask openings",
    "lcsc_bom_cpl": "Include components without LCSC numbers in BOM and CPL",
    "bom_manufacturer_columns": "Add Manufacturer and MPN columns to the BOM",
}


def _path(value: str) -> Path:
    """Resolve user paths against the invocation directory."""
    return Path(value).expanduser().resolve()


def _parser() -> argparse.ArgumentParser:
    """Keep help and argument parsing independent of KiCad and wx."""
    from .dblib import DEFAULT_LIBRARY, LIBRARY_CONFIGS

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    database = commands.add_parser("database", help="Manage the parts catalog")
    download = database.add_subparsers(required=True).add_parser(
        "download", help="Download and verify a parts catalog"
    )
    download.add_argument("--library", choices=LIBRARY_CONFIGS, default=DEFAULT_LIBRARY)
    download.add_argument("--output-dir", type=_path, required=True)

    generate = commands.add_parser(
        "generate", help="Export a saved PCB", allow_abbrev=False
    )
    for command in (parser, database, download, generate):
        command.add_argument(
            "--verbose",
            action="store_true",
            default=False if command is parser else argparse.SUPPRESS,
            help="Show the Python traceback on failure",
        )
    generate.add_argument("board", type=_path, help="Saved .kicad_pcb file")
    generate.add_argument(
        "--output-dir", type=_path, help="Destination for the ZIP, BOM and CPL"
    )
    generate.add_argument(
        "--settings",
        type=_path,
        help="Plugin JSON settings to overlay on shipped defaults",
    )
    generate.add_argument(
        "--catalog", type=_path, help="Read an existing parts catalog"
    )
    rules = generate.add_mutually_exclusive_group()
    rules.add_argument(
        "--global-db",
        type=_path,
        help="Global corrections when the project has no local rules",
    )
    rules.add_argument(
        "--no-corrections",
        action="store_true",
        help="Allow uncorrected placement when the project has no local rules",
    )
    generate.add_argument(
        "--variant",
        default="",
        help="Omit for the base board. Default also selects the base unless a variant is named Default.",
    )
    generate.add_argument("--layers", type=int, choices=(1, *range(2, 21, 2)))
    generate.add_argument(
        "--erc", action="store_true", help="Check the matching .kicad_sch"
    )
    generate.add_argument(
        "--schematic",
        type=lambda value: Path(value).expanduser().absolute(),
        help="Run ERC on this root schematic",
    )
    generate.add_argument(
        "--require-impedance",
        action="store_true",
        help="Require enabled, reviewed impedance reports",
    )
    generate.add_argument(
        "--allow-warnings",
        action="store_true",
        help="Proceed on warnings, still fail on errors",
    )
    generate.add_argument(
        "--run-hooks", action="store_true", help="Run the configured pre/post scripts"
    )
    generate.add_argument(
        "--record-generation",
        action="store_true",
        help="Increment the project generation counter",
    )
    generate.add_argument(
        "--keep-plots", action="store_true", help="Keep raw Gerber and drill files"
    )
    generate.add_argument(
        "--check-only",
        action="store_true",
        help="Validate without publishing, running hooks or updating the counter",
    )
    for key, description in _SWITCHES.items():
        name = "drc" if key == "force_drc" else key.replace("_", "-")
        generate.add_argument(
            f"--{name}",
            action=argparse.BooleanOptionalAction,
            dest=key,
            help=description,
        )
    return parser


def _settings(args: argparse.Namespace) -> dict[str, Any]:
    """Apply explicitly requested settings and switches in memory."""
    from .core.settings_defaults import apply_invariants, load_defaults, merge_settings

    defaults = load_defaults(str(_ROOT))
    stored = (
        json.loads(args.settings.read_text(encoding="utf-8")) if args.settings else {}
    )
    if not isinstance(stored, dict):
        raise TypeError("Settings must be a JSON object")
    settings = merge_settings(defaults, stored)
    for section in ("general", "gerber", "hooks", "jlcfootprint"):
        if not isinstance(settings.get(section), dict):
            raise TypeError(f"Expected an object for settings section {section}")
    for key in _SWITCHES:
        section = "general" if key == "order_number" else "gerber"
        if not isinstance(settings[section].get(key), bool):
            raise TypeError(f"{section}.{key} must be true or false")
        override = getattr(args, key)
        if override is not None:
            settings[section][key] = override
    hooks = settings["hooks"]
    for key in ("pre_script", "post_script"):
        if not isinstance(hooks.get(key), str):
            raise TypeError(f"hooks.{key} must be a string")
        if args.run_hooks and hooks[key].strip():
            # The hook runs in the PCB directory, which can differ from the caller's.
            hooks[key] = str(_path(hooks[key].strip()))
    if type(hooks.get("timeout_seconds")) is not int or hooks["timeout_seconds"] < 1:
        raise ValueError("hooks.timeout_seconds must be a positive integer")
    if settings["gerber"]["force_drc"] and not settings["gerber"]["fill_zones"]:
        logging.warning("DRC requires zone filling. Enabling fill_zones.")
    apply_invariants(settings)
    return settings


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Return zero on success, one on execution failure and two for usage errors."""
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "generate":
            if args.board.suffix.lower() != ".kicad_pcb" or not args.board.is_file():
                parser.error(f"Expected a saved .kicad_pcb file: {args.board}")
            if args.check_only:
                args.run_hooks = args.record_generation = args.keep_plots = False
            elif args.output_dir is None:
                parser.error("generate requires --output-dir unless using --check-only")
            if args.erc and args.schematic is None:
                args.schematic = args.board.with_suffix(".kicad_sch")
            try:
                settings = _settings(args)
            except (TypeError, ValueError, OSError) as error:
                parser.error(f"Invalid settings: {error}")
    except SystemExit as error:
        return int(error.code)

    try:
        if args.command == "database":
            from .parts_catalog import download_catalog

            sys.stdout.write(f"{download_catalog(args.library, args.output_dir)}\n")
        else:
            from .cli_generation import generate_board

            generate_board(args, settings)
    except Exception as error:
        if args.verbose:
            traceback.print_exc()
        if isinstance(error, ImportError):
            sys.stderr.write(
                f"Missing dependency: {error}. Use KiCad Python for generation and install requests.\n"
            )
        else:
            sys.stderr.write(f"{args.command} failed: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    if not __package__:
        # Support source and PCM directory names without registering an editor action.
        __package__ = "_jlcpcb_cli"
        package = ModuleType(__package__)
        package.__path__ = [str(_ROOT)]
        sys.modules[__package__] = package
        sys.path.append(str(_ROOT / "lib"))
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
