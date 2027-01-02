# Pandy Slicer

[![Build](https://github.com/gccammelli/pandy-slicer/actions/workflows/build.yml/badge.svg?branch=main)](https://github.com/gccammelli/pandy-slicer/actions/workflows/build.yml)
[![Coverage](https://codecov.io/gh/gccammelli/pandy-slicer/graph/badge.svg)](https://codecov.io/gh/gccammelli/pandy-slicer)
[![Latest release](https://img.shields.io/github/v/release/gccammelli/pandy-slicer)](https://github.com/gccammelli/pandy-slicer/releases/latest)
[![License](https://img.shields.io/github/license/gccammelli/pandy-slicer)](LICENSE)
[![Open issues](https://img.shields.io/github/issues/gccammelli/pandy-slicer)](https://github.com/gccammelli/pandy-slicer/issues)

Bambu Studio's and OrcaSlicer's slicers in a container, so the [Pandy](https://github.com/gccammelli/pandy) app can print MakerWorld
models on a Bambu Lab printer in **LAN-only mode**, where Bambu's cloud slicing isn't available.

```
MakerWorld (Pandy's Models tab) ──3MF──▶ Pandy ──3MF──▶ Pandy Slicer ──sliced file (FTPS)──▶ printer
                                           └──────────── start the print (MQTT or Home Assistant) ─────▶
```

It runs Bambu Studio's and OrcaSlicer's own command lines, unmodified, and adds what printing from a phone needs:

- **Your printer, whatever the profile was made for**: a P1S or A1 profile is converted to your printer, keeping the
  designer's settings, as Bambu Studio's printer switch does.
- **Safe prints**: missing printer G-code is filled in from Bambu's preset, and a file without the printer's start
  sequence (homing, bed leveling, purge line) is refused.
- **Plate pictures** kept from the project, for Pandy's history and Skip Parts.
- **Advanced slicer settings** in Pandy, with per-print quality, strength, support, adhesion and speed overrides.
- **Upload** to the printer over FTPS, checking its certificate against Bambu's CAs.

x86-64 only (Bambu Studio is published for x86-64 Linux). About 2.5 GB of disk.

## Install: Home Assistant add-on

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fgccammelli%2Fpandy-slicer)

Or by hand: Settings › Add-ons › Add-on store › ⋮ › **Repositories**, add `https://github.com/gccammelli/pandy-slicer`.
Then install **Pandy Slicer** and start it (the first start downloads Bambu Studio: give it a few minutes). Pandy
finds it through Home Assistant by itself (Home Assistant's ingress), so there's no address to enter and no port to
open: it works wherever Pandy reaches Home Assistant. Pandy's Home Assistant user must be an administrator.

## Install: Docker, anywhere

```
git clone https://github.com/gccammelli/pandy-slicer
cd pandy-slicer
echo "PANDY_SLICER_TOKEN=$(openssl rand -hex 24)" > .env
docker compose up -d
```

Then in Pandy (Me › Settings › **Slicer for MakerWorld prints**) enter `<that computer's IP>:8737` and the token from
`.env`. The token is required: without one the slicer refuses every request that doesn't come through Home Assistant.
Don't expose port 8737 to the internet.

## API

| | |
|---|---|
| `GET /health` | `{"ok": true, "version": "<Bambu Studio version>", "engines": [{"id": "bambu", …}, {"id": "orca", …}], "plain_plates": true}` |
| `GET /settings` | Versioned list of supported advanced process settings and their allowed values |
| `POST /slice?plate=1&name=<name>` | body: the 3MF; answers the sliced `.gcode.3mf`, with a JSON summary in `X-Pandy-Result`. Its `warnings` lists what Bambu Studio warned about the plate, such as floating regions without supports; they never make the slice fail |
| `X-Pandy-Slicer-Settings` | Optional JSON object of selected settings, for example `{"wall_loops":"3","sparse_infill_density":"20"}`. The response confirms them in `applied_settings` after checking the sliced project. |
| `&engine=orca` | slice with OrcaSlicer instead of Bambu Studio (see [OrcaSlicer](#orcaslicer)). The response's `engine` names the slicer that did it; a slicer that isn't there is refused |
| `&filaments=<JSON list>` | the spools to print a project with, where they differ from its filaments: one entry per project filament, `null` to keep it, for example `[null,{"type":"PETG","id":"GFG99","color":"#FFFFFF"}]`. Each is sliced with Bambu Studio's settings for that filament ID on that printer, or for the material when the ID isn't Bambu's. The response names the presets in `applied_filaments`; a material without settings for the printer is refused. `GET /settings` answers `"filaments": true` when this is supported |
| `&printer=<preset>` | re-target to that Bambu printer preset first, e.g. `Bambu Lab X1 Carbon 0.4 nozzle` |
| `&upload=1` | also put it on the printer: headers `X-Printer-Ip`, `X-Printer-Serial`, `X-Printer-Code`; answers `{"path": "cache/<name>.gcode.3mf", "plates": […]}`; for an X2D, P2S, H3C or P3C the path is `ftp:///cache/<name>.gcode.3mf`, the only address they start a file from. Only through Home Assistant's ingress, so the access code never travels in plain HTTP; directly, download the sliced file and send it to the printer yourself |

Send `Authorization: Bearer <token>` (not needed through Home Assistant's ingress, which checks who is asking itself).
One slice at a time. The slicer always uses Bambu's own printer G-code (start, end, filament change) for the
project's printer, and refuses sliced files with temperatures beyond any Bambu printer's limits.
A plate with parts that Bambu Studio's command line would print as solid plastic is refused, naming them: OrcaSlicer's
seam parts, PrusaSlicer's negative parts, modifiers, support blockers and support enforcers, and those of any program for
an object with several copies when the file's `Application` entry doesn't start with `BambuStudio-` (Bambu Studio and
OrcaSlicer both write that).
Overrides that conflict with object- or layer-specific settings anywhere in the model are refused rather than
silently ignored. Uncheckable third-party object settings are also refused; filament flow can limit requested speeds.

## OrcaSlicer

MakerWorld projects are made for Bambu Studio, and OrcaSlicer reads some of their settings differently or not at all.
So it gets its own presets for the printer, process and filaments, with the designer's changed settings on top, and of
the project only what says where things are. Changed settings it doesn't have are listed in `warnings`. A print is
refused when OrcaSlicer has no settings for the printer (H3C, P3C) or the material, replaces a setting, or would leave an
object off the plate. The same checks as for Bambu Studio run on the sliced file. The two slicers' results differ.

## Development

```
python3 -m unittest discover tests     # the slicer's own logic, no Bambu Studio needed
docker build -t pandy-slicer pandy_slicer
```

Every Monday a workflow checks for a new Bambu Studio release. When there is one, it moves the add-on to it, checks it
builds and Bambu Studio starts, and opens a pull request with the end-to-end checks to do before merging. Merging
releases it to Home Assistant.

## Contributing

Bug reports, feature requests and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for tests, privacy rules and the required before/after visual evidence for user-facing changes.

## Credits

[Bambu Studio](https://github.com/bambulab/BambuStudio) and [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) (both
AGPL-3.0), downloaded unmodified at build time. Bambu's CA
certificates from the [Home Assistant Bambu Lab integration](https://github.com/greghesp/ha-bambulab) (MIT).

Developed by Giancarlo Cammelli. MIT licence. Like it? [Buy me a coffee](https://buymeacoffee.com/cammelli).

[![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/cammelli)
