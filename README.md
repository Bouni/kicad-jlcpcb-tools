# ![The main window](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/jlcpcb-icon.png) KiCAD JLCPCB tools

<a href="https://ko-fi.com/I3I364QTM" target="_blank"><img src="https://ko-fi.com/img/githubbutton_sm.svg" height="30px"/></a> <a href="https://www.buymeacoffee.com/bouni" target="_blank"><img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" height="30px"/></a> <a href="https://github.com/sponsors/Bouni" target="_blank"><img src="https://img.shields.io/badge/-Github Sponsor-fafbfc?style=flat&logo=GitHub%20Sponsors" height="30px"/></a>

***

<img src="https://img.shields.io/badge/KiCAD-v7-green"/> <img src="https://img.shields.io/badge/KiCAD-v8-purple"/> <img src="https://img.shields.io/badge/KiCAD-v9-ff69b4"/> <img src="https://img.shields.io/badge/KiCAD-v10-blue"/>

***

[![Update parts database](https://github.com/Bouni/kicad-jlcpcb-tools/actions/workflows/update_parts_database.yml/badge.svg)](https://github.com/Bouni/kicad-jlcpcb-tools/actions/workflows/update_parts_database.yml)

***

Plugin to generate all files necessary for JLCPCB board fabrication and assembly

- Gerber files
- Excellon files
- BOM file
- CPL file
- JLCPCB controlled-impedance workbook and self-contained HTML companion, when enabled for the board

Furthermore it lets you search the JLCPCB parts database and assign parts directly to the footprints which result in them being put into the BOM file.

Click the JLCPCB Tools toolbar button again to bring the open window for
the current board back into focus, even if it was minimized.

On KiCad 10 boards with named [design variants](#design-variants-kicad-10),
compare and edit variants side by side and generate separate fabrication outputs.

![The main window](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/main.png)

![The parts library window](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/part_library.png)

![The parts details dialog](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/part_details.png)

## Installation 💾

### KiCAD PCM

Add my custom repo to *the Plugin and Content Manager*, the URL is:

```sh
https://raw.githubusercontent.com/Bouni/bouni-kicad-repository/main/repository.json
```

![image](https://user-images.githubusercontent.com/948965/147682006-9e1dd74a-79d3-492b-a108-15d284acf2b1.png)

From there you can install the plugin via the GUI.

### Git

Clone this repo into your KiCad `scripting/plugins` folder.

> [!TIP]
> You can open the plugins directory directly from KiCad to avoid locating the path manually:
> In the *PCB Editor*, choose **Tools → External Plugins → Open Plugin Directory** (or **Reveal Plugin Folder in Finder** on macOS), or open **Preferences → PCB Editor → Action Plugins** and click the folder icon. From that directory, open a terminal and run `git clone https://github.com/Bouni/kicad-jlcpcb-tools.git`.

Alternatively, navigate to the folder in your terminal:

**Windows (Command Prompt)**

```cmd
cd "%USERPROFILE%\Documents\KiCad\<version>\scripting\plugins"
git clone https://github.com/Bouni/kicad-jlcpcb-tools.git
```

**Windows (PowerShell)**

```powershell
cd "$HOME\Documents\KiCad\<version>\scripting\plugins"
git clone https://github.com/Bouni/kicad-jlcpcb-tools.git
```

**Linux**

```sh
cd ~/.local/share/kicad/<version>/scripting/plugins
git clone https://github.com/Bouni/kicad-jlcpcb-tools.git
```

**macOS**

```sh
cd ~/Documents/KiCad/<version>/scripting/plugins
git clone https://github.com/Bouni/kicad-jlcpcb-tools.git
```

> [!NOTE]
> `<version>` can be `7.0`, `8.0`, `9.0`, or `X.YY` depending on the version you use. You may need to create the `scripting/plugins` folder if it does not exist.

After cloning, choose **Tools → External Plugins → Refresh Plugins** in the *PCB Editor* (or restart KiCad) to load the plugin.

### Flatpak :warning:

The Flatpak installation of KiCAD currently does not ship with pip and requests installed. The later is required for the plugin to work.
In order to get it working you can run the following 3 commands:

1. `flatpak run --command=sh org.kicad.KiCad`
2. `python -m ensurepip --upgrade`
3. `/var/data/python/bin/pip3 install requests`

See [issue #94](https://github.com/Bouni/kicad-jlcpcb-tools/issues/94) for more info.

### Where your settings and databases are

A plugin installed with the Plugin and Content Manager keeps its `settings.json` and its data folder `jlcpcb` (parts database, global corrections and part preferences) in KiCad's settings, in the folder `plugins/com.github.bouni.kicad-jlcpcb-tools` below:

- Windows: `%APPDATA%\kicad\<version>`
- macOS: `~/Library/Preferences/kicad/<version>`
- Linux: `~/.config/kicad/<version>`, or `~/.var/app/org.kicad.KiCad/config/kicad/<version>` with Flatpak

A git checkout keeps both in its own folder instead.

What this means for you:

- **Updating** the plugin does not touch that folder. Older versions kept everything in the plugin's own folder, and the first start after the update moves it. Close all other KiCad windows before that: one that still runs the older version would look for its files in the old place. If another KiCad version uses these databases through its "Database directory", choose the new folder there.
- **The databases stay in the plugin's folder** if KiCad's settings are on another drive, if there are links in `jlcpcb`, or if one of the plugin's settings leads into it. They work there, and updates keep them, but KiCad says after every update that it couldn't delete the folder. To stop that, close all KiCad windows and move `jlcpcb` to the folder above, or move it anywhere else and choose it as "Database directory". Delete the old `jlcpcb` if it is still there afterwards. The plugin's log names the reason and both folders.
- **Uninstalling** the plugin leaves it behind. If you no longer need your settings and databases, delete it afterwards. The parts database takes up about 800 MB, or 5 GB with all parts.
- **A new KiCad version**, such as 11.0 after 10.0, starts with a new folder. To keep your settings and databases, close KiCad and copy the old folder to the new place.
- **To keep the databases somewhere else**, choose a "Database directory" in the plugin's settings.

## Usage 🥳

To access the plugin choose `Tools → External Plugins → JLCPCB Tools` from the *PCB Editor* menus

Checkout this screencast, it shows quickly how to use this plugin:

![KiCAD JLCPCB example](https://raw.githubusercontent.com/Bouni/kicad-jlcpcb-tools/main/images/showcase.gif)

### Design variants (KiCad 10+)

Create named variants in KiCad and transfer them to the PCB to use the variant
table. Boards without named variants keep the ordinary parts table.

- **Compare variants side by side**, with Ref, Footprint, Side, PCB angle, and Correction columns fixed on the left when space permits. Ref stays fixed in narrower windows.
- **Spot differences quickly** through highlighted settings and yellow outlines around the affected variant’s cells in each component row.
- **Focus on differing component settings** with **Differences only** in the toolbar above the table.
- **Edit each variant independently:** Value, LCSC assignment, and BOM/POS/POP (populated) flags. Select components within one variant for batch assignments, flag changes, and copying.
- **Copy and paste selected components between variants:** Copy transfers Value, LCSC and BOM/POS/POP settings for every selected component; select the same components in another variant and Paste. Use **Copy cell value** for an individual value, or **Copy to variants…** to choose fields and destination variants.
- **Drag variant headers to reorder them** and bring variants together for comparison.
- **Compare price and stock availability** using compact indicators and hover details.
- **Choose an Output variant** to generate its BOM, placement, and fabrication files. This, and reviewing the variant's controlled impedance, stops with an error if the project's custom rules give a pad different solder mask or paste margins on its two sides, or give vias without tenting different mask margins.
- **Review placement corrections for the Output variant** in the Correction column. Exact LCSC rules follow that variant's assigned part; pattern rules use Default's reference, Value, and placed footprint.

Assignments and flags are stored in the KiCad board; save the PCB to preserve edits.

The examples below use sample component data in the main JLCPCB Tools
window. Pointer and click cues make the actions easier to follow.

#### Edit settings and see differences

Change a setting in one variant to compare it with **Default**. Here,
turning off **POP** (populated) for **R4** in **Economy** highlights the
changed cell and outlines Economy’s cells in that row. The yellow outline
remains visible while the row is selected.

Turn POP back on to match Default and clear R4’s difference highlight.

![Turning R4 Economy POP off shows a yellow difference highlight on the selected row; turning it on again clears the highlight.](images/design-variants-edit-differences.gif)

#### Show differences only

Select **Differences only** in the toolbar above the table to focus on
differing component settings. In this example, enabling the checkbox
leaves **R1** and **R3** visible. Clear it to bring all five rows back.

![Enabling Differences only shows R1 and R3; clearing the checkbox restores all five component rows.](images/design-variants-differences-only.gif)

#### Reorder variant columns

Drag a variant header to move its entire group of columns. Here,
**Premium** moves before **Economy**.

The translucent column preview follows the pointer, while the insertion
marker and **Drop before Economy** label show the destination. Release the
header to change the order to **Default**, **Premium**, **Economy**.

![Dragging Premium before Economy shows a translucent column preview and drop position, followed by the reordered variant columns.](images/design-variants-column-dragging.gif)

### Controlled impedance

Controlled impedance is an option that JLCPCB offers. To convey which traces should be impedance matched JLCPCB requires a `Required_impedance_control.xlsx` to be included in the design .zip file. If one is not included in your design package, JLCPCB will contact you and request that you provide this file.

It can be somewhat time consuming and repetative to update this file each time your layout changes, but not any more. This plugin can automatically generate the complete `Required_impedance_control.xlsx` file, including target impedances, reference layers AND all of the highlighted nets from the layout.

![Highlighted 50 ohm CPWG net](images/controlled_impedance_example.png)

Generation also includes a self-contained `Required_impedance_control.html` companion in the board's Gerber ZIP for web viewing of the generated output.

Controlled impedance needs KiCad 10 or newer. On older KiCad the toolbar reads **Needs KiCad 10**.

Review tracking records the latest workbook-preview view time and each signal layer's approval time in that same database. Image-view dates are hidden during review; the HTML companion shows UTC and distinguishes current from historical captures/settings. Older records show **Not recorded**. Timestamps are saved with the configuration, not on Cancel, and do not replace the required image/layer review.

For inspection and regression testing, [two combined RF example boards](examples/impedance/README.md) cover short and long top/bottom/inner routes, single-ended and differential coplanar/noncoplanar designs, and layer transitions with different widths. These repository test assets are separate from production settings; their impedance dimensions are nominal, not solver-certified.

## Keyboard shortcuts

Windows can be closed with ctrl-w/ctrl-q/command-w/command-w (OS dependent) and escape.
Pressing enter in the keyword text box will start a search.

### Toggle BOM / CPL attributes

Click a checkbox in the **BOM** or **POS** column to include a footprint in that file or leave it out. With several footprints selected, clicking the checkbox of one of them sets them all to the same state.

The **Toggle** buttons do the same for the selected footprints: if any of them is left out, all are included, and otherwise all are left out.

### Select LCSC parts from the JLCPCB parts database

Select one or multiple footprints, click select part. You can select parts with equal value and footprint using the Select alike button.
In the upcoming modal dialog, search for parts, select the one of your choice and click select part.
The LCSC number of your selection will then be assigned to the footprints.

![Footprint selection](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/footprint_selection.png)

To type or paste an LCSC number instead, right-click the selected footprints and choose **Enter LCSC…**. It accepts a part number such as `C25804` or a product link copied from lcsc.com or jlcpcb.com. The number may be one the downloaded parts library does not list: JLC can still assemble LCSC-only parts it buys in through pre-order or global sourcing, and your library may be older than the part. The plugin asks once before assigning such a number. With no library downloaded there is nothing to check against, so it assigns without asking.

The part selector helps the same way: search for one LCSC number, and if the results don't show that exact part, a button beside the result count assigns it with one click.

To unassign a part, right-click the selected footprints and choose **Remove LCSC number**.

### Automatic schematic saving

Closing JLCPCB Tools saves LCSC assignments and **Exclude from BOM** to the
project's schematics. On KiCad 10 schematics it also saves **Exclude from
position files** (POS), so **Update PCB from Schematic** retains that setting.
The plugin does not add a POS field to older sheets. If KiCad 10 cannot
store an exclusion on such a sheet, JLCPCB Tools lists it in
`jlcpcb/schematic-save-report.txt`. Save the affected sheet in KiCad 10 or
later, close Schematic Editor and reopen and close JLCPCB Tools before
updating the PCB.

The manual **Export to schematic** button has been removed. On boards with
design variants, closing always saves **Default**. Selecting a named variant
for fabrication leaves its schematic overrides unchanged.

A missing assignment field preserves the schematic's existing part number;
an explicit empty assignment clears it. Invalid or conflicting assignments are
preserved and reported while safe assignments still save. Footprints are linked
to symbols by KiCad's UUID paths, so changed or duplicate references do not
redirect a save. PCB-only footprints need no schematic update. Stale or ambiguous
links are preserved and reported.
For reused sheets, a shared field is updated only when every instance is linked
and agrees on that field. A linked multi-unit component updates all authenticated
units together; incomplete or ambiguous component membership is preserved.

Ordinary unassigned parts and PCB-only footprints close quietly. If an unassigned
PCB footprint has a part number in the schematic, use KiCad's **Update PCB from
Schematic** to transfer it to the board. This is an advisory, not a save failure.
When a conflict, invalid assignment, or unresolved link needs attention, the plugin keeps the complete report
at `jlcpcb/schematic-save-report.txt`, identifying affected footprints and the
reasons. Interactive closing also shows a warning; forced shutdown saves the
report without a prompt. A later complete save removes an outdated report.
Safe partial saves can complete; they do not authorize archival of active legacy
recovery data.

Projects that already have a `jlcpcb/project.db` see a one-time notice explaining
that the schematic is now the durable store. Before the first automatic write,
the plugin also keeps a permanent zip at
`jlcpcb/schematics-before-plugin-attributes.zip` so you can restore the previous
sheets if needed.

The plugin uses the project's associated schematics and writes only the sheets
whose LCSC, BOM or POS settings changed. Before replacing a sheet it keeps its previous
version as an `_old` backup under `jlcpcb/schematic-backups`, laid out like the
project's own folders. Earlier versions kept that backup beside each sheet; the
plugin no longer updates those `<sheet>.kicad_sch_old` files, so you can delete
them. Projects without an associated schematic close
without writing one. If a schematic is locked, the default **Cancel** keeps the
plugin open so you can close Schematic Editor and retry. **Save Anyway** approves
only the listed locks; **Close without saving** leaves the schematic unchanged.
Save errors also let you keep the window open or close without saving the
remaining changes. Earlier sheets may already have been saved if a later write
fails. A forced application shutdown cannot wait for these prompts: locked or
failed saves are logged and the window closes.

This saves schematic files. Use KiCad's PCB save command to persist changes to
the PCB itself. An already-open Schematic Editor does not reload exported files
automatically and can overwrite them if you choose **Save Anyway**.

### Where part assignments are stored

The live KiCad board is the sole source of LCSC assignments, with or without
named design variants. Selecting, pasting, or clearing a part updates the native
footprint fields or the selected variant's fields. **Save the PCB in KiCad to
persist these changes.** Refreshing the plugin reads the current board, including
edits made outside the plugin.

Both table modes recognize `LCSC`, `JLC`, and `JLCPCB` assignment fields,
optionally followed by `Part`, `Part Number`, `Part Num`, `Part No`, `PartNr`,
`PN`, `Number`, `Code`, or `ID`; case, spaces, and punctuation are ignored.
Conflicting or invalid assignments appear unassigned. Selecting or clearing a part updates
all recognized assignment fields together. Assignments and schematic saves preserve
existing alias names. A nonempty assignment creates a hidden `LCSC` field when no
recognized alias exists. Other prefixed fields, such as `JLCPCB Rotation` or
`LCSC custom code`, remain metadata; move part numbers from such fields into a
recognized assignment field.

KiCad omits private symbol fields from **Update PCB from Schematic**. The
plugin preserves those fields during automatic saves. A hidden public field
still participates in synchronization. If a private `LCSC` field prevents
the plugin from adding a new public `LCSC` field, the plugin reports the
conflict and skips the part number for all linked units of that component.
Other components and independent BOM and POS changes can still save. Add a
public assignment field with an unused name, such as `JLCPCB`, to the
affected symbol and retry the save.

![KiCad Symbol Properties showing a 10k 0603 resistor with LCSC field C25804](images/schematic-lcsc-field.png)

*KiCad Symbol Properties with sample data for a 10k 0603 resistor (C25804).*

Previously, ordinary boards used database or CSV assignments while boards with
named variants read native fields. Editing or clearing Default, then removing
the last named variant, could therefore restore an obsolete database assignment.
Both modes now read and edit the board; the former schematic/database priority
setting no longer applies.

On opening, the plugin checks an existing `jlcpcb/project.db` for recoverable
legacy assignments before applying part preferences or displaying the initial
BOM. It imports a valid LCSC number only when the board assignment field is
missing and the reference, value, footprint, and BOM/POS flags exactly match
the historical row. Every linked schematic unit must also have no assignment or
the same part number. PCB-only footprints and projects confirmed to have no
schematic can recover directly into native fields, even if the PCB retains old
symbol paths. Unreadable project files and missing declared sheets do not count
as an absent schematic. KiCad 10's generated placeholder for a layout-only
project does not require a schematic file. Within a discovered hierarchy, stale
or ambiguous links remain unresolved.
Existing native values, explicit clears, invalid or conflicting
fields, unresolved links, and disagreeing shared instances are preserved.
Recovery imports neither stock nor flags and does not require a parts catalog.
Save the PCB to retain recovered assignments.

Once recovery is durable in the saved schematic or PCB, the active `part_info`
table is renamed to `part_info_retired`, preserving its rows and schema. Existing
archives remain intact; later archives use names such as `part_info_retired_2`.
The plugin rechecks the table's schema and data inside the archive transaction
so another window's changes cannot be archived using an outdated recovery check.
Before archival, the plugin reads the saved current PCB and sibling PCBs in the
same directory. macOS AppleDouble metadata sidecars are excluded. Recovery needed
by another board stays active, including recovery needed by temporary PCB copies.
The migration report names blocking sibling files and repeats only new notices;
acknowledgment does not allow archival. Obsolete rows can
be archived only when those saved boards confirm they are no longer needed;
an unsaved deletion or footprint change is insufficient. Native-only recovery
stays active until you explicitly save the PCB. The plugin never saves it for
you. Cancellation, incomplete saves, unresolved recovery, and unreadable saved
boards retain the recovery table for a later retry.

The durable `jlcpcb/legacy-migration-report.json` records the source board, old
legacy value, chosen native value or clear, and the reason for each recovery
decision, retaining original provenance and the latest board snapshot without
adding a full snapshot for every session. It survives schematic-report cleanup
and archival. When an existing native value or explicit clear supersedes a
legacy number, an interactive close
shows the previously unseen decisions once. Forced shutdown leaves that notice
pending for the next interactive close. Failed audit writes retain recovery data
and retry later without reapplying imported assignments. If the audit still cannot
be written, keep the plugin open to retry. Explicitly closing without the audit
or forcing shutdown can lose observations that could not be written to disk.

Archived assignments are never imported again, and legacy CSV files are never
automatically imported. Archival preserves generation counters, corrections,
other tables, and CSV files. Reading or refreshing assignments does not create
or modify `part_info`; the notice acknowledgment and generation counter use
the separate `metadata` table.

Supplier descriptions and other part details are cached in memory by LCSC
number and fetched again as needed. A part's assembly process and
Standard-only class are the exception: they are saved by LCSC number in
`global.db` in the data folder, so a board opened again shows them at once,
and they are fetched again in the background once they are 30 days old.
Stock and pricing come from the currently selected parts catalog; they are
not persisted as board assignments.

### Part preferences

Part preferences remember which LCSC part to use for a value and footprint combination across projects. Two independent settings are enabled by default:

- **Remember my part preferences** remembers each successful part selection or pasted LCSC assignment. The latest explicit assignment replaces the preference; opening a board does not change preferences.
- **Parts preferences fill in empty LCSC assignments** fills blank LCSC assignments once each time the plugin window opens. Existing assignments are preserved. DNP parts and parts excluded from BOM or POS are skipped.

Applying part preferences, including automatic filling on opening, writes the
native board fields. Save the PCB to keep those assignments.

While **Remember my part preferences** is on, removing an LCSC number in the parts list also forgets the part preference that names it, for every project, so the assignment is not filled in again on the next opening. Assignments on your boards stay. With the setting off the preference is kept, and an eligible blank assignment may fill again. The right-click actions **Save part preferences** and **Apply part preferences** remain available even when automation is disabled. Use **Part preferences** to delete, import, or export preferences. Deleting a preference does not remove assignments from your boards.

### Moving between plugin versions

Going back to an older version, or using two versions side by side, is not something the plugin is designed for:

- **Part assignments** are stored on the board, so save the PCB before you switch. An older version keeps its own list as well and can show a part number you have since changed or cleared.
- **Global corrections and part preferences** are kept in `global.db` in the data folder since version 2026.12.10, and in `corrections.db` and `mappings.db` before that. A newer version imports an older version's files once, and only into lists that are still empty in `global.db`. The default corrections, downloaded at the first start, already fill the list of corrections. After that, neither version sees what you add in the other.
- **To restore an older `corrections.db` or `mappings.db`** from a backup, close KiCad, move `global.db` out of the data folder, put the old files in and start the plugin again. This replaces both lists, so export them first if you want to keep anything.
- **To carry entries over**, export them as CSV in one version and import that file in the other. Corrections are exported from and imported into the list that is active, so do this on a board without its own corrections. Imported entries replace those for the same footprint pattern, or the same footprint and value. An export from an older version includes the default corrections it downloaded. Corrections for a single LCSC part number are not in the CSV, and older versions do not have them.
- **The databases** stay in KiCad's settings. Version 2026.12.10 finds them through "Database directory", which the move sets in the old `settings.json`. Versions 2026.04.01 to 2026.04.03 bring their own `settings.json`, so choose the folder there yourself. Older versions have no such setting and start with empty databases.
- **Fabrication files** made with an older version do not use the global corrections you entered in a newer one. Check part numbers and rotations before you order.

### Generate fabrication data

To build the same files from a saved PCB in CI or a KiCad jobset, see
[Command-line generation](docs/cli.md).

Generate all necessary assembly files for your board with a simple click.

A new directory called `jlcpcb` is created, and in there, two separate folders are created, `gerber` and `production_files`.

In `gerber/<board-name>`, all necessary `*.gbr` and `*.drl` files are generated and zipped into the `production_files` folder, ready for upload to JLCPCB. Each board has a separate plotting directory.
The zipfile is named `GERBER-<projectname>.zip`

Also in the `production_files` folder, two files are generated, `BOM-<projectname>.csv` and `CPL-<projectname>.csv`.

Footprints are included into the BOM and CPL files according to their `exclude from BOM` and `exclude from POS` attributes. A footprint with no pads, such as a logo, a QR code or a heatsink, is in neither file unless it has an LCSC number or an MPN. Any of these field names holds an MPN: `MPN`, `Manufacturer Part`, `Manufacturer Part Number`, `Manufacturer_Part_Number`, `MFR.Part` or `MFR_Part_Number`. The log warns when one left out has text in another part number field, such as `Mouser Part Number`, or two LCSC numbers in one field.

Footprints can share a reference if they are the same part, as the copies on a
panel are, or if none of them is assembled. Without an LCSC number, their MPNs
have to match too. A logo or other footprint left out
for having no pads or part number can share any reference. Otherwise
**Generate** stops and lists them, with what differs and where each one is. Give
each footprint its own reference, or make the copies match, then generate again.

Before writing files, **Generate** compares the selected BOM with the local
parts catalog for supported fixed resistors, capacitors and inductors. For
example, if R1 changes to 100 kΩ but its LCSC number still identifies a 10 kΩ
resistor, the review shows both values. **Cancel** lets you correct the part.
**Generate anyway** leaves the assignment intact and checks it again next time.
An intentional substitute keeps triggering the warning until the footprint's
Value matches the assigned part. Reselecting the same part does not silence it.

The review also warns when a reference suggests a different part type, such as
a resistor assigned a capacitor, even if the capacitance is missing. A zero-ohm
resistor triggers a warning when the plugin recognizes a capacitance on `C1`
or an inductance on `L1`, such as `100nF` or `10uH`. This lets you label an
intentional jumper `0R` or `0R (10uH slot)`. The check reads the whole Value,
so extra text such as `100nF 50V` can also suppress this warning.

A zero-ohm part assigned to a 10 kΩ resistor still triggers the value warning.
If the catalog resistance is unclear, the part is listed as unchecked because
it could be a jumper.

Supported parts include film, through-hole ceramic, hybrid and polymer
capacitors, color-ring inductors and current-sense resistors. Only the
nominal value is compared, even when a description also lists voltage,
current or series resistance.

The comparison uses the current BOM and catalog even on the first export.
It recognizes equivalent values such as `4K7` and `4.7kΩ`. Assigned passives
with missing or ambiguous data are listed as unchecked in the log and in the
review if it opens. If the catalog is unavailable, the log explains why the
check could not finish. Cached parts can still be checked during an update.
Run **Generate** again after downloading or updating the catalog. Verify the
package, tolerance and other specifications separately.

A footprint's CPL `Mid X`/`Mid Y` is the center of the bounding box of its soldered pads: NPTH holes and paste-only pads are left out, and a footprint without soldered pads uses its own position.

Optional pre/post generation hook scripts can be configured in settings.

- The pre-hook runs before generation and can block generation on failure (with Continue/Cancel prompt).
- The post-hook runs only after successful generation.

See [HOOKS.md](HOOKS.md) for configuration details and available environment variables.

![The fabrication files](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/fabrication_files.png)

### Export Additional JLC Specific Layers

Some boards you have manufactured will require additional layers in your Gerber. For example, when manufacturing flex PCBs with a stiffener, JLC requires a layer outlining the stiffener layer (top/bottom), dimensions and the stiffener material properties (material, thickness etc). Export these additional JLC specific layers in your production files with a simple modification.

Additional layers can be exported by creating layers with `JLC_` as the prefix of the layer name. You can access and edit the layer names in *Board Setup/Board Stackup/Board Editor Layers*

This tool will automatically export all additional layers with the JLC_ prefix and add them to the production files in `GERBER-<projectname>.zip`

![Export Additional JLC Specific Layers](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/additional_jlc_layers.png)

## Footprint rotation correction

JLCPCB seems to need corrected rotation information. @matthewlai implemented that in his [JLCKicadTools](https://github.com/matthewlai/JLCKicadTools) and I adopted his work in this plugin as well.
You can download Matthews file from GitHub and manage your own corrections in the Rotation manager.

See [Importing and repairing corrections](CORRECTIONS.md) for supported CSV
formats, validation rules, and recovery of invalid records from older versions.

### Rotations from JLC's own footprints

The setting **Use JLC footprint data for rotations** turns the parts by a comparison instead of by the correction rules: the plugin fetches the footprint JLCPCB has for each part's LCSC number, finds out how it is turned against the footprint on your board, and writes the placement file (CPL) to match. It is off by default.

- **In the parts list** the *Correction* column becomes *Rotation*. It shows how each part is turned, for example `90°`, and `pending` until JLCPCB's footprint has arrived. A part the comparison can't tell shows its correction rule as before, for example `270°, 0.0/0.0 (fpt)`.
- **A narrow *JLC* column** says what the comparison found. Rest the mouse on it to read why, and click its title to sort the parts that need a look to the top.

  | Sign | Meaning |
  | --- | --- |
  | red ✗ | JLCPCB's footprint does not fit yours, or its drawings contradict each other |
  | amber ! | The part is turned to match, but have a look: the fit has a flaw, or your correction rule for that LCSC number says something else |
  | grey ? | The comparison can't tell how the part is turned |
  | grey ‖ | JLCPCB's footprint could not be fetched |
  | grey ◷ | JLCPCB's footprint has not arrived yet |
  | green ✓ | The part is turned to match JLCPCB's footprint |
  | blue ✓ | The part is turned as you set it |

- **Double-click a sign or a rotation** for the details: a drawing of JLCPCB's pads over yours, turned as the placement file turns the part, and the facts behind the verdict. There you can also **set the rotation yourself**, with a note on why. Your turn comes before everything else, is kept in the project, and holds for every part with the same LCSC number on the same pads. *Clear* takes it back.
- **The right-click menu** has a *JLC footprint* submenu. *Details…* opens the same dialog. *Re-fetch data* gets JLCPCB's footprints of the selected parts again. *Re-check board* compares every part once more, and fetches only what is missing. *Refresh board data* fetches the whole board's footprints again, and *Clear cache* first deletes those kept for all your projects.
- **When you generate**, the plugin waits for footprints that have not arrived. *Skip* goes on without them, *Cancel* stops. The log lists how every part is placed.
- **Your correction rules** still place every part the comparison can't tell: JLCPCB may have no footprint for it, or one that doesn't match yours. The review before generating names these parts and what the rule did, and opens by itself when a wrong angle could matter, for a polarized part for instance. A rule for the LCSC number (*Add Correction by LCSC*) counts as your answer for that part. Where the comparison does tell, no rule is applied, and the log says where one would have turned the part differently.
- **Place parts at JLC's package origin** gives each compared part's position as the origin of JLCPCB's footprint instead of the middle of its pads.
- **Network**: the LCSC numbers on your board are sent to EasyEDA, JLCPCB's design tool, at a slow pace. The answers are kept beside the parts library, so each part is fetched once.
- **Boards with KiCad variants** still use the correction rules, and so does the [command line](docs/cli-data.md#placement-corrections).

[jlcfootprint/README.md](jlcfootprint/README.md) explains how the footprints are compared.

## Icons

This plugin makes use of a lot of icons from the excellent [Material Design Icons](https://materialdesignicons.com/)

## Development

1. Fork repo
2. Git clone forked repo
3. Install pre-commit `pip install pre-commit`
4. Setup pre-commit `pre-commit run`
5. Create feature branch `git switch -c my-awesome-feature`
6. Make your changes
7. Commit your changes `git commit -m "Awesome new feature"`
8. Push to GitHub `git push`
9. Create PR

Make sure you make use of pre-commit hooks in order to format everything nicely with `black`
In the near future I'll add `ruff` / `pylint` and possibly other pre-commit-hooks that enforce nice and clean code style.

### Tests

With Docker and [`act`](https://nektosact.com/installation/) installed, run the
complete test workflow:

```sh
python scripts/run_tests.py
```

See [testing instructions](docs/testing.md) for architecture and output options.

### Settings

`default_settings.json` holds the settings a fresh install starts from and is the only
settings file tracked in git. A checkout writes the settings you actually use to
`settings.json` beside it, which is git-ignored, so toggling a checkbox while developing
no longer shows up as a change to commit.

On every launch the stored settings are layered over the defaults, so a setting added by
a newer version arrives with its default rather than being missing. Add new settings to
`default_settings.json`; `tests/test_settings_defaults.py` fails if a setting the code
reads has no default shipped for it.

## How to rebuild the parts database

The parts database is rebuilt by the [update_parts_database.yml GitHub workflow](https://github.com/Bouni/kicad-jlcpcb-tools/blob/main/.github/workflows/update_parts_database.yml)

You can reference the steps in the 'Update database' section for the commands to run locally.

## python libraries

lib/ contains the necessary python packages that may not be a part of the KiCad python distribution.

These packages include:

- packaging

To install a package, such as 'packaging':

```python
pip install packaging --target ./lib
```

To update these packages:

```python
pip install packaging --upgrade --target ./lib
```

Future versions of KiCad may have support for a requires.txt to automate this process.

## Standalone mode

Allows the plugin UI to be started without KiCAD, enabling debugging with an IDE like pycharm / vscode.

Standalone mode is under development.

### Limitations

- All board / footprint / value data are hardcoded stubs, see standalone_impl.py

### How to use

To use the plugin in standlone mode you'll need to identify three pieces of information specific to your Kicad version, plugin path, and OS.

#### Python

The <i><b>{KiCad python}</b></i> should be used, this can be found at different locations depending on your system:

| OS     | Kicad python                                                                                |
|--------|---------------------------------------------------------------------------------------------|
|Mac     | /Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/3.9/bin/python3 |
|Linux   | /usr/bin/python3                                                                            |
|Windows | C:\Program Files\KiCad\8.0\bin\python.exe                                                   |

#### Working directory

The <i><b>{working directory}</b></i> should be your plugins directory, ie:

| OS     | Working dir                                                |
|--------|------------------------------------------------------------|
|Mac     | ~/Documents/KiCad/<version>/scripting/plugins/             |
|Linux   | ~/.local/share/kicad/<version>/scripting/plugins/          |
|Windows | %USERPROFILE%\Documents\KiCad\<version>\scripting\plugins\ |

> [!NOTE]  
> <version> can be 7.0, 8.0, 9.0, or X.YY depending on the version you use

#### Plugin folder name

The <i><b>{kicad-jlcpcb-tools folder name}</b></i> should be the name of the kicad-jlcpcb-tools folder.

- For Kicad managed plugins this may be like

> com_github_bouni_kicad-jlcpcb-tools

- If you are developing kicad-jlcpcb-tools this is the folder you cloned the kicad-jlcpcb-tools as.

#### Command line

- Change to the working directory as noted above
- Run the python interpreter with the <i><b>{kicad-jlcpcb-tools folder name}</b></i> folder as a module.

For example:

```sh
cd {working directory}
{kicad_python} -m {kicad-jlcpcb-tools folder name}
```

For example on Mac:

```sh
/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/3.9/bin/python3 -m kicad-jlcpcb-tools
```

For example on Linux:

```sh
cd ~/.local/share/kicad/8.0/scripting/plugins/ && python -m kicad-jlcpcb-tools
```

For example on Windows:

```cmd
& 'C:\Program Files\KiCad\8.0\bin\python.exe' -m kicad-jlcpcb-tools
```

#### IDE

- Configure the command line to be '{kicad_python} -m {kicad-jlcpcb-tools folder name}'
- Set the working directory to {working directory}

If using PyCharm or Jetbrains IDEs, set the interpreter to Kicad's python, <i><b>{Kicad python}</b></i> and under 'run configuration' select Python.

Click on 'script path' and change instead to 'module name',
entering the name of the kicad-jlcpcb-tools folder, <i><b>{kicad-jlcpcb-tools folder name}</b></i>.

## How to release new versions of this plugin

[bouni-kicad-repository](https://raw.githubusercontent.com/Bouni/bouni-kicad-repository/main/repository.json) holds the
plugin's versions in the format KiCad's Plugin and Content Manager (PCM) expects. Two kinds of build go there:

- **Nightly builds.** Every night the 'Nightly build' workflow (nightly.yml) takes the newest commit on main that passed
  the 'Tests' workflow. If no nightly has it yet, the workflow tags it `nightly-YYYY-MM-DD`, creates a pre-release and
  publishes it as version `YYYY.MMDD` with status *development*.
- **Releases.** A maintainer releases the commit of a nightly that has been out for a while, as a new tag `YYYY.MM.NN`
  and a new build with status *stable*.

KiCad offers an update only when it is newer and at least as stable as the installed version, and it installs the
newest stable version by default. So users on a release are offered only releases, and users who choose a nightly in
the plugin manager's version list are offered every newer nightly. A release is never newer than a nightly of the
same year, so nightly users stay on nightlies.

### Releasing a nightly

1. Pick a nightly from the [releases page](https://github.com/Bouni/kicad-jlcpcb-tools/releases) that a newer
   nightly has followed, say `nightly-2026-12-14`.
1. Under Actions, run the 'Release' workflow (release.yml) with that tag.
1. The workflow tags the same commit with the next number of the month, say `2026.12.11`, creates a GitHub release
   with generated notes, and publishes it.

The workflow refuses a nightly unless a newer one is in the plugin manager, so that nightly users already have
something newer than the release, and a nightly older than the last release, which would offer stable users older
code. At the start of a year it also refuses
until that year's first nightly is in the plugin manager, because until then a release would be newer than every
nightly and nightly users would be moved to it. That nightly must install on every KiCad version the release does, or
users of the others would still be moved. The 'Nightly build' workflow makes the year's first nightly on its first
night even if main has not changed.

A release can still be published by hand, without a nightly. Its tag needs three parts, such as 2026.12.11, because
two-part versions belong to nightlies:

1. Visit the releases page ![Release step 1](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/release_step_1.png)
1. Click on 'Choose a tag', enter the next release number, say 2025.04.01 for example, and click on 'Create Tag' ![Release step 2](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/release_step_2.png)
1. Click 'Generate release notes' ![Release step 3](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/release_step_3.png)
1. If the release notes looks good, click on 'Publish release' ![Release step 4](https://github.com/Bouni/kicad-jlcpcb-tools/raw/main/images/release_step_4.png)

### How a tag reaches the plugin manager

1. In the <b>kicad-jlcpcb-plugin</b> repository, the 'KiCAD PCM packaging' workflow (kicad-pcm.yml) runs. Publishing
   a release starts it, and the 'Nightly build' and 'Release' workflows call it. It:
   1. Checks out the tag and works out its PCM version and status (scripts/release_versions.py)
   1. Creates the appropriate pcm archive
   1. Uploads the zip as an asset to the tag's GitHub release
   1. Uses benc-uk/workflow-dispatch@v1 to trigger the 'Rebuild repository' workflow in
      [bouni-kicad-repository](https://github.com/Bouni/bouni-kicad-repository), and waits for it, so that a failed
      rebuild fails this workflow too. This needs the `PERSONAL_TOKEN`
      secret: a fine-grained token for bouni-kicad-repository only, with read and write access to Actions.
1. Automatically in the <b>bouni-kicad-repository</b>, the 'Rebuild repository' (rebuild.yml) workflow runs 'generate.py'
   1. generate.py adds the version with its status to packages.json, keeps the newest nightlies
      (`DEVELOPMENT_KEEP` in generate.py) and any older one still needed for some KiCad version, writes the list of
      files an update must not delete (`KEEP_ON_UPDATE`), and updates repository.json
1. The plugin should now be visible to users via the plugin manager.

An installed plugin keeps the user's files in KiCad's settings (core/user_data.py). The list is for an update from a
version that kept them in the plugin's folder, so that they are still there for the new version to move.
An update deletes the plugin's folder except for the files that list matches: settings.json and everything in jlcpcb/.
(If KiCad fails to unpack the update, or the user cancels it, KiCad deletes those as well.)
KiCad reads the list from packages.json for an update from the repository, and from the zip's metadata.json only for
'Install from File...'. So a change to `keep_on_update` in PCM/metadata.template.json needs the same change to
`KEEP_ON_UPDATE` in generate.py. The 'Nightly build' workflow fails while the two differ.

If a step fails, for example because the token has expired, run 'KiCAD PCM packaging' again from the Actions tab with
the tag once the cause is fixed. It reuses the zip an earlier run put on the release, and never replaces it: a new
build would differ from it, and installs would fail on the checksum the plugin manager lists. It refuses a tag the
plugin manager already lists, which needs nothing more. If several nightlies failed, re-run only the newest,
and any older one that installs on a KiCad version the newest does not. generate.py refuses a nightly that the
newer ones it keeps would drop at once, with "would be dropped at once", which does no harm. Tags from before nightly
builds cannot be packaged this way, because their commits lack scripts/release_versions.py: run 'Rebuild repository' in
bouni-kicad-repository by hand with the values of the release's zip instead.
