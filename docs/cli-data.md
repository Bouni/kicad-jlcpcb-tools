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
