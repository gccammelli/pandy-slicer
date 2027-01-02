# Changelog

## 1.8.2

- An upload for an H3C or P3C now answers with an `ftp:///cache/…` address, as Home Assistant's Bambu Lab integration
  uses for these printers. Not tried on a real H3C or P3C.
- With OrcaSlicer, a print with one filament sliced for another spool takes that spool's colour (the file kept the
  project's).
- With OrcaSlicer, settings on height ranges that it doesn't have are now listed as a warning.

## 1.8.1

- A plain model is sliced for the build plate you chose with OrcaSlicer too (it used the High Temp
  Plate, or on the X1 series the Cool Plate).
- A plain model with no plate chosen is sliced for the printer's usual plate, the Textured PEI Plate, with either slicer.
  Bambu Studio used the Cool Plate, with a colder bed, and refused PETG.

## 1.8.0

- OrcaSlicer 2.5.5 is in the add-on next to Bambu Studio, which stays the default. It needs a Pandy version with the slicer
  choice. A project made for Bambu Studio is sliced with OrcaSlicer's own settings plus the designer's changes; what
  OrcaSlicer has no setting for is listed as a warning, and a print it can't do as asked is refused, never handed to the
  other slicer. It has no settings for the H3C and P3C.

## 1.7.1

- A project converted for another printer, with a spool chosen for only some of its filaments, now gets the right purge
  volumes: the other filaments were handed to Bambu Studio without their IDs, which gave far too little purge.
- A project in one filament keeps its prime tower when it is converted or gets another spool, which matters for a smooth
  time-lapse.
- The purge volumes are also calculated again when the chosen spool fills a colour that the project left empty.

## 1.7.0

- A project can be printed in another material than its designer chose: with a Pandy version that sends the loaded spools,
  each filament that differs is sliced with Bambu Studio's own settings for that spool and printer (temperatures, cooling,
  flow and speed limits). The settings of the designer's filament were always used before.
- A plain model, or a project, in a material Bambu Studio has no settings for on that printer is refused, naming the material.
  A plain model was sliced as Bambu PLA Basic before.
- A project in several filaments keeps its prime tower setting when it is converted to another printer or a filament is
  replaced. Bambu Studio switched the tower off before.
- When a chosen spool is another filament or colour than the project's, in a print with several filaments, the purge
  volumes are calculated again.
- Printing on the X2D works: its sliced files are no longer refused for a missing start sequence (nor are the P2S's
  and A2L's), its certificate is trusted, and the print starts from the right address. Thanks to TomK.
- Through the add-on, prints on the P2S get the address it accepts too (it answered 0500-4002, "Unsupported print file path
  or name", before).
- The collision check has the same rules as Pandy's again. New refusals: a smooth time-lapse from OrcaSlicer whose layers
  begin without a Z hop, material laid from a height or place that isn't known, probing and shifted coordinates after the
  print has begun, and moves written in a way slicers don't.
- Plates in two filaments for the P3C, H3C and A1 mini are no longer refused by mistake, nor is the P3C's own end code.
- The check of a large plate takes about 300 MB less memory. Tall plates in two filaments are checked in seconds instead
  of minutes; very large ordinary ones take up to twice as long, 4.4 instead of 2.2 seconds for 19 MB of G-code.
- A plate on which something prints where the prime tower does is refused. Bambu Studio refuses an object that crosses the
  tower's outline, but not one that is wholly within it: with two filaments both print in the same place.
- Temperatures count in lower case and after spaces, too, and one that is no plain number is refused.
- If the check itself fails, the reason says so, and the file is still refused. A result without a sliced plate is refused.
- A plate with parts that Bambu Studio's command line would print as solid plastic is refused, and the message names them:
  OrcaSlicer's seam parts, PrusaSlicer's negative parts, modifiers, support blockers and support enforcers, and those of
  an object with several copies when the file's `Application` entry doesn't start with `BambuStudio-`.

## 1.6.0

- Bambu Studio's warnings about a plate, such as floating regions without supports, are returned with the sliced file.
  Pandy versions newer than 1.5.9 show them and ask before the print starts. They were dropped before.
- A model whose name is in another script, such as Chinese or Cyrillic, can be sliced and downloaded. The download failed
  after slicing before.
- Sliced files are checked for collisions before they go to the printer, as Pandy checks its own: no move may drive
  the nozzle, the toolhead or the gantry rod into what is already printed, which matters when objects print one after
  another (by object). A file that would is refused, naming the line and the object.
- Printing works on an A1 that never confirms the upload. When the transfer ends without an answer, the add-on checks
  whether the whole file is on the printer; before, it reported an error and the print never started. Thanks to override80.

## 1.5.4

- Bambu Studio 02.09.02.65.
- The add-on starts again on Home Assistant installs where it couldn't read its options or run Bambu Studio
  (`Permission denied` in the log). Thanks to override80.

## 1.5.3

- Minimal or script-generated 3MF projects that name Bambu presets in `project_settings.config` without carrying every
  base key (`nozzle_diameter`, `printable_height`, `printable_area`, `filament_ids`) no longer crash Bambu Studio. Missing
  base preset keys are filled in from the named system presets while keeping all project overrides.

## 1.5.2

- Bambu Studio 02.09.01.70.

## 1.5.1

- The "line" infill pattern is now labelled "Rectilinear", the name Bambu Studio uses.

## 1.5.0

- Pandy can change quality, strength, support, adhesion and speed for a single print. Unchanged options keep the
  project's profile, and the slicer verifies the chosen options in the sliced file.

## 1.4.3

- Slicing a project for a dual-nozzle printer such as the H2D works again. The printer's preset keeps its extruder type and default
  process in a parent preset that the slicer didn't read, so Bambu Studio failed with "unsupported ExtruderType". The whole preset
  chain is now used.

## 1.4.2

- When the sliced file can't be put on the printer (wrong access code, printer busy or unreachable), the slicer answers HTTP 424 with the
  reason and logs it. It used 502, which Home Assistant and Cloudflare replace with their own page, so Pandy only showed
  "Pandy Slicer isn't answering".

## 1.4.1

- If something unexpected goes wrong while slicing, the slicer now answers with the reason (and logs it) instead of dropping the connection,
  which Home Assistant showed as a bare "502". The log also shows how long each slice took.

## 1.4.0

- Printing an STL model (from Thingiverse or Printables) now uses the filament you pick in Pandy: its type (PLA, PETG, ABS, ...) and
  colour. The slicer takes Bambu's own settings for that type on your printer, so the temperatures are right, and the sliced
  file records the colour.
- It also uses the build plate you choose (before, an STL always sliced for the Cool Plate).
- The filament's settings are now read in full, so the filament weight is reported correctly (it showed 0 g).

## 1.3.0

- The slicer can now slice an STL model, not only MakerWorld projects. Pandy sends the STL wrapped in a plain 3MF; the slicer uses
  Bambu's standard settings for your printer, in Bambu PLA Basic, and places the model on the plate.

## 1.2.0

- A token is now required for direct access (port 8737); without one, only Home Assistant's ingress is let in.
- Uploading to the printer (`upload=1`) works only through Home Assistant, so the access code never travels in plain HTTP.
- The project's printer G-code is always replaced with Bambu's own for that printer, and sliced files with temperatures
  beyond Bambu printers' limits are refused.
- Printer presets are looked up by name only, uploads are size-checked before unpacking, and at most 4 connections are
  served at once.
- The printer's certificate is checked against Bambu's certificates only.
- Bambu Studio's download is checked against its SHA-256, and the slicer runs as an unprivileged user.

## 1.1.1

- A 3MF that isn't a Bambu Studio project gets a clear error instead of a dropped connection ("502 Bad Gateway"
  through Home Assistant).

## 1.1.0

- Pandy reaches the add-on through Home Assistant (ingress): no address or port to set up, and it works wherever
  Pandy reaches Home Assistant. Needs Pandy 1.0.8 or newer.
- Port 8737 is now off by default (turn it on under Network for direct access). The token applies only there. If you
  entered this add-on's address in Pandy, remove it there (Me › Settings › Slicer › Remove).
- "Open web UI" shows that the slicer is running.

## 1.0.1

- Installs on Home Assistant: the Ubuntu base is set in the Dockerfile (Home Assistant ignored the old build.yaml
  and built on Alpine).

## 1.0.0

- Slices 3MF projects (MakerWorld print profiles) with Bambu Studio 02.08.02.61's command line, and puts the result
  on the printer over FTPS.
- Re-targets a profile made for another Bambu printer to yours, keeping the designer's settings, as Bambu Studio's
  printer switch does.
- Fills in missing printer G-code from Bambu's preset, and refuses files without the printer's start sequence
  (homing, bed leveling, purge line).
- Keeps the project's plate pictures (the command line can't draw them without a screen).
- Optional token.
