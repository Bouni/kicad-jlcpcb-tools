# Data for unattended generation

## Placement corrections

The CLI reads the same rotation and position rules as the Corrections Manager.
Keep the project's `jlcpcb/project.db` beside the board in the checkout. A
`correction` table in that database selects project-local rules, even when it is
empty. Project rules always take precedence.

For projects without local rules, choose one of these options.

- Pass `--global-db PATH` with a copy of the plugin's `global.db` to use your
  global rules, including exact LCSC part numbers. A pattern CSV omits those
  part-specific rules.
- Pass `--no-corrections` to allow uncorrected placements when there are no
  project rules. This option preserves any local rules the project contains.

The CLI reads these rules without creating databases, running migrations or
downloading defaults. If the active database is unreadable, contains invalid
rules or has an unfinished transfer of known corrections, generation stops.
Use the [Corrections Manager](../CORRECTIONS.md) to repair it before retrying.

These rules also apply when the file you pass with `--settings` turns on
**Use JLC footprint data for rotations**. The setting has no effect on the CLI,
and the log says so. The CPL can then differ from the one the editor generates.

## Parts catalog

Basic fabrication uses the LCSC assignments in the saved PCB and works offline.
Supply a parts catalog for passive component checks and the optional Manufacturer
and MPN columns. Catalogs contain supplier information, separate from placement
corrections.

Use a dedicated cache directory, separate from the editor's data folder.
The downloader refuses to overwrite a catalog containing legacy rotation rules.
Run the download once, then reuse the resulting database across builds. This
example assumes project-local corrections and KiCad Python.

```sh
python cli.py database download --library current-parts --output-dir cache
python cli.py generate board.kicad_pcb --output-dir build --catalog cache/current-parts-fts5.db
```

The download command accepts `current-parts`, `basic-preferred`, `all-parts` and
`empty`. It checks the downloaded ZIP, SQLite integrity, required columns and
full-text search before replacing the selected file. If a download fails, the
previous catalog stays in place. When SQLite reports a corrupt cache, the
downloader preserves the damaged file beside the replacement with a unique
`.damaged` suffix and logs its path. If a database lock or access error prevents
the downloader from checking for legacy rotation rules, the refresh stops.

Generation opens the specified catalog read-only and stops if it is missing
or unusable. Omit `--catalog` to skip catalog lookups. Generation never downloads
a replacement automatically.
