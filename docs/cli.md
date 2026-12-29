# Command-line generation

Run `cli.py` from the plugin folder or pass its path to Python. Use KiCad
7–10's Python with matching `pcbnew`, wxPython and `requests`. On Linux without
a desktop, prefix generation commands with `xvfb-run -a` for KiCad's plotter.

Save the PCB with its LCSC assignments, population flags and exclusions.
If you rely on automatic part preferences or legacy assignment recovery,
open the plugin and save those changes first. The CLI uses the saved board.
These examples assume KiCad 8 or newer and project-local placement corrections.

```sh
python cli.py generate board.kicad_pcb --check-only
python cli.py generate board.kicad_pcb --output-dir build --erc
```

If a populated BOM part has no saved LCSC field and a matching legacy
assignment in `jlcpcb/project.db`, the CLI lists the references and part
numbers and stops. Open JLCPCB Tools, review the recovered assignments and
save the PCB. The CLI leaves the board and legacy table alone. With
`--allow-warnings`, generation continues using only the saved assignments.
An explicitly cleared field stays empty.

If the project has no local corrections, supply `--global-db PATH` or explicitly
allow uncorrected placements with `--no-corrections`. See
[placement corrections and catalog setup](cli-data.md) for details. To locate
`global.db`, see [where the plugin stores data](../README.md#where-your-settings-and-databases-are).

The second command writes `GERBER-board.zip`, `BOM-board.csv` and
`CPL-board.csv` to `build/`. The ZIP includes drill files and maps. Add
`--keep-plots` to retain the raw files under `build/gerber/GERBER-board/`.
If a layer change would leave stale plots there, use a fresh destination.
For a KiCad 10 design variant, pass its exact name with `--variant Lite`. This adds
`--variant-Lite` to the filenames. Omit the option for the base board.
`--variant Default` selects the base unless a named variant called
`Default` exists, in which case the named variant takes precedence.

## Settings and checks

Use `--settings FILE` to overlay JSON settings on the
[shipped defaults](../default_settings.json). Command-line options take
precedence. For example, a board without an order-number marker can use
this settings file to disable that check and omit values from the plots.

```json
{
  "general": {"order_number": false},
  "gerber": {"plot_values": false}
}
```

- Use `--layers N` to override the board's copper layer count. Use
  `--plot-values` or `--no-plot-values` to override the example above.
  Run `python cli.py generate --help` for all switches.
- DRC runs by default on a private copy of the prepared board. DRC requires
  zone filling. For KiCad 7, pass `--no-drc` and omit ERC. Both checks need
  KiCad 8 or newer and a matching `kicad-cli` on PATH or set in `KICAD_CLI`.
  On macOS, for example, set
  `export KICAD_CLI=/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli`.
  Keep project libraries available during checks. Paths using `${KIPRJMOD}`
  in the project footprint and symbol tables point to the original project.
- `--erc` checks the schematic with the same base name as the PCB.
  `--schematic FILE` selects another root schematic and enables ERC. The CLI
  copies the hierarchy to a private directory so KiCad can write its local
  settings there. Changing the root, a referenced sheet or the project
  settings after ERC stops the build.
- `--check-only` validates the build, including enabled impedance reports,
  without publishing files, running hooks or recording a generation.
  You can omit `--output-dir` for this mode.
- Review warnings stop generation by default. `--allow-warnings` accepts
  warnings. Errors and missing approvals still stop generation.

For catalog checks and optional BOM manufacturer columns, download once
and pass the database to subsequent builds.

```sh
python cli.py database download --library current-parts --output-dir cache
python cli.py generate board.kicad_pcb --output-dir build \
  --catalog cache/current-parts-fts5.db --bom-manufacturer-columns
```

## Controlled impedance

Review and save the selected output in **Configure** on KiCad 10. Keep
`jlcpcb/project.db`, the PCB, project and custom rule files together with
their relative paths intact. An enabled review adds both
`Required_impedance_control.xlsx` and `Required_impedance_control.html`
at the root of the Gerber ZIP. Use `--require-impedance` for releases that
must fail if the database or enabled configuration is missing.

```sh
python cli.py generate board.kicad_pcb --variant Lite \
  --require-impedance --output-dir build
```

Match the reviewed copper stack, KiCad and wx versions, fonts and PCB Editor
theme on the build machine. A change in rendered images can invalidate an
approval even on an unchanged PCB. Restore the reviewed environment or
[review the changes in KiCad](controlled-impedance.md) and save again.
The CLI cannot grant approvals.

## Exit status and hooks

Exit status 0 means success, 1 means generation or download failed, and 2
means the arguments or settings were invalid. Add `--verbose` to either
command to include a Python traceback on runtime failure. A failure
during checks or generation leaves the previous bundle in place, so upload
artifacts only after success. The CLI leaves a hidden `.jlcpcb-generation.lock`
file in the destination to prevent simultaneous runs from mixing their outputs.
Use separate destinations for parallel jobs.

Use `--run-hooks` to run [configured scripts](../HOOKS.md) from trusted
settings. Relative script paths start at the directory where you invoked the
CLI. The scripts run in the PCB directory. A failed pre-hook stops generation.
A failed post-hook reports failure after the files have been published.
Use `--record-generation` to
update the project counter in `jlcpcb/project.db`.

## KiCad jobsets

In [KiCad 9 or newer](https://docs.kicad.org/9.0/en/kicad/kicad.html#_available_job_types),
add **Special: Execute Command**. Use full paths for Python, the script and
the PCB, and configure the job to fail on a nonzero exit. Send output to
KiCad's temporary jobset folder so the destination collects the files.

```sh
python cli.py generate board.kicad_pcb --output-dir "${JOBSET_OUTPUT_WORK_PATH}"
```

## GitHub Actions

This example assumes a project with `board.kicad_pcb`, local corrections
and the plugin pinned as a Git submodule at `tools/jlcpcb`. On a Linux runner
with KiCad 10, wxPython, Requests, Xvfb and xauth installed, add these steps
to the job that builds your release.

```yaml
steps:
  - uses: actions/checkout@v7
    with:
      submodules: true
  - name: Generate manufacturing files
    run: |
      xvfb-run -a /usr/bin/python3 tools/jlcpcb/cli.py generate \
        board.kicad_pcb --output-dir build
  - uses: actions/upload-artifact@v7
    with:
      name: manufacturing
      path: build/
      if-no-files-found: error
```
