# Working on kicad-jlcpcb-tools with coding agents

Ground rules for coding agents and review agents. A maintainer can make an exception to
any of them.

## How much protection to build

This plugin helps one person choose JLCPCB parts and make fabrication files in KiCad. It
isn't a database or a file system, so two limits apply:

- **KiCad's API is the ceiling.** It gives us no way to lock the board while we work, and no
  check of ours can add one.
- **KiCad itself is the bar.** Don't make an operation safer than KiCad makes its own.
  Where KiCad would fail, the plugin may fail too.

In practice:

- **Fix what goes wrong in normal use.** That includes races between the plugin's own UI
  and background threads.
- **Name the real trigger before you add a guard:** the user action or the KiCad call that
  sets it off. A test double that forces the failure isn't one, and neither is an argument
  about timing.
- **For anything less likely, add a check only when it's cheap,** a few lines where the
  problem would show. If it needs new state, a parameter passed through several layers or
  more test code than the feature, leave it out and say so in one line of the PR description.
- **Decline the far-fetched,** such as KiCad force-stopped in a debugger halfway through a
  step, one board edited in two copies of KiCad, or a schematic deleted between two reads.
  KiCad gives no guarantee there either.
- **Stop at the second finding of the same kind.** Ask whether the rule behind both is worth
  having before you patch again.

## Code review rules

- **These block a merge:** in normal use, wrong fabrication files, a damaged board or
  schematic, lost part assignments, a crash or a freeze; a broken architecture rule; a file
  whose license doesn't fit this MIT project. Anything else is a suggestion, and the author
  can decline it in one line.
- **Say in each finding** what the user does, what goes wrong, and whether this PR
  introduced it. A problem that was already on `main` doesn't block the PR.
- **Review the whole PR once.** Later rounds cover only what changed since, and don't bring
  back a declined finding. Otherwise every round finds something new in code that was
  already reviewed.
- **Check a finding before you act on it.** It can be right about the code and still have no
  real trigger, or cost more to fix than it's worth.

## Architecture

- **Reach KiCad only through `kicad_backend/`.** `plugin.py` imports `pcbnew` and hands it
  over; other code works with the backend's records, never with live KiCad objects. KiCad 11
  has no `pcbnew`. The modules that still break this rule are listed in `pyproject.toml` and
  `tests/test_pcbnew_handoffs.py`, and those lists only get shorter.
- **Keep `app/` free of `wx` and `pcbnew`.** It returns data and decisions and never opens a
  dialog. The window asks the user and passes the answer back.

## Code and pull requests

- **Plugin code must run on Python 3.9,** which KiCad still ships. Use `Optional[X]` instead
  of `X | None`, no `match`, and nothing from `typing` that arrived in 3.10 or later.
  `db_build/` and `common/` are exempt: they run as a GitHub Action on a newer Python, and
  plugin code doesn't import them.
- **Plugin code can't install packages.** Use the standard library, `wx`, `requests` and what
  is in `lib/`.
- **Every commit is ruff-clean.** Run `ruff check` and `ruff format --check` first, with the
  ruff version in `.github/workflows/linter.yml`, and reformat only the lines you meant to
  change.
- **Put new logic in `app/` or a plain module,** not in a window class, so that it can be
  tested without a GUI.
- **Test what the code does, not how it's written,** so that the tests support the next change
  instead of blocking it. A bug fix comes with a test that fails without it.
- **Explain any change to the BOM, CPL or Gerbers of an existing board.** Those files go to
  the factory.
- **One feature, one PR,** with its related cleanup. Unrelated fixes get their own PR.
- **Put the reasons in the commit message.** Every commit lands on `main`; PR comments don't.
- **Name the source and license of anything you copy in,** test files included.
