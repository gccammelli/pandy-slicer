"""Pandy Slicer: slices 3MF projects (MakerWorld print profiles) with Bambu Studio's or OrcaSlicer's command line, for Pandy.

GET  /health                   -> {"ok": true, "version": "..."}; with OrcaSlicer also "engines": [{"id", "name", "version"}]
GET  /settings                 -> supported advanced process settings; "filaments": true when /slice takes them
POST /slice?plate=1            body: the .3mf -> the sliced .gcode.3mf (headers X-Pandy-Result: JSON summary, whose
                               "warnings" lists what Bambu Studio warned about the plate, such as floating regions)
     &bed_type=<Bambu bed code> optionally overrides the selected plate's bed metadata before slicing
     &filament_type=PETG       plain models only (an STL): the filament's type, as Bambu's or a generic preset for the printer
     &filament_color=%23RRGGBB plain models only: its colour (the printer's default for the type when absent)
     &filaments=<JSON list>    projects only: the spools to print with where they differ from the project's filaments, one entry
                               per project filament, null to keep it: [null,{"type":"PETG","id":"GFG99","color":"#FFFFFF"}].
                               Those are sliced with Bambu's own preset for that filament and printer, never with the
                               designer's; "applied_filaments" in the result names the presets used
     &engine=orca              slices with OrcaSlicer (orca.py) instead of Bambu Studio; "engine" in the result says which did
     &printer=<preset>         re-targets the project to that Bambu printer preset first ("Bambu Lab X1 Carbon 0.4 nozzle"),
                               keeping the designer's changed settings, as Bambu Studio's printer switch does
     X-Pandy-Slicer-Settings   optional JSON object of validated global process overrides
POST /slice?plate=1&upload=1   same, then puts the file on the printer over FTPS and answers JSON
                               {"path": "cache/<name>.gcode.3mf", "plates": [...], "warnings": [...]}, where the path
                               is "ftp:///cache/<name>.gcode.3mf" for an X2D, P2S, H3C or P3C; the printer's
                               address, serial and access code come in the X-Printer-Ip, X-Printer-Serial and X-Printer-Code headers.

Requests need "Authorization: Bearer <PANDY_SLICER_TOKEN>", except through Home Assistant's ingress, where Home
Assistant has already checked who is asking; with no token set, only ingress is let in. upload=1 is accepted only through
ingress, so the printer's access code never crosses the network in plain HTTP. One slice runs at a time.
Standard library only.
"""
import ftplib
import functools
import glob
import hmac
import html
import io
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import traceback
import threading
import zipfile
import xml.etree.ElementTree as ET
import sys
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orca  # noqa: E402  (next to this file, in the image and in the repository)
import sequence  # noqa: E402

# Home Assistant's ingress proxy: the only client with this address, and it lets through only signed-in users.
INGRESS_PROXY = "172.30.32.2"
BAMBU = os.environ.get("BAMBU_STUDIO", "/opt/bambu-studio/AppRun")
PORT = int(os.environ.get("PANDY_SLICER_PORT", "8737"))
TOKEN = os.environ.get("PANDY_SLICER_TOKEN", "").strip()
# As a Home Assistant add-on, the token is set in the add-on's Configuration tab.
OPTIONS = os.environ.get("PANDY_OPTIONS", "/data/options.json")
if os.path.exists(OPTIONS):
    try:
        with open(OPTIONS) as _f:
            TOKEN = (json.load(_f).get("token") or TOKEN).strip()
    except (OSError, ValueError) as _e:  # without the token, only ingress is let in
        print(f"Couldn't read the add-on options: {_e}")
MAX_BYTES = 200 * 1024 * 1024
# Unpacked size limits for uploaded projects, so a small zip can't inflate into gigabytes in memory.
MAX_UNZIPPED = 1024 * 1024 * 1024
MAX_ENTRIES = 5000
# Bambu printers' highest settable temperatures (H2D nozzle 350 °C, beds 120 °C, chamber 65 °C).
MAX_NOZZLE, MAX_BED, MAX_CHAMBER = 350, 120, 65
# Open connections at once: one slices, the others wait their turn or get "busy".
MAX_CONNECTIONS = 4
SLICE_TIMEOUT = int(os.environ.get("PANDY_SLICER_TIMEOUT", "900"))
# How long the printer may stay silent while a file is being stored on it. It often never confirms the transfer, so this is
# also how long a finished upload waits before the stored size is checked instead.
TRANSFER_TIMEOUT = 30
# All the time spent asking for the stored size after an unconfirmed transfer; a request slot is held meanwhile.
RECOVERY_TIMEOUT = 60
LOCK = threading.Lock()

def number(group, key, label, unit, minimum, maximum, integer=False):
    return {"group": group, "key": key, "label": label, "type": "integer" if integer else "number",
            "unit": unit, "min": minimum, "max": maximum}


def choice(group, key, label, *options):
    return {"group": group, "key": key, "label": label, "type": "choice",
            "options": [{"value": value, "label": text} for value, text in options]}


SETTINGS = [
    number("Quality", "layer_height", "Layer height", "mm", 0.05, 0.6),
    number("Quality", "initial_layer_print_height", "First layer height", "mm", 0.05, 0.6),
    choice("Quality", "seam_position", "Seam position", ("nearest", "Nearest"), ("aligned", "Aligned"), ("back", "Back"), ("random", "Random")),
    choice("Quality", "ironing_type", "Ironing", ("no ironing", "Off"), ("top", "Top surfaces"), ("topmost", "Topmost surface"), ("solid", "All solid layers")),
    number("Strength", "wall_loops", "Wall loops", "", 1, 20, True),
    number("Strength", "top_shell_layers", "Top shell layers", "", 0, 20, True),
    number("Strength", "bottom_shell_layers", "Bottom shell layers", "", 0, 20, True),
    number("Strength", "sparse_infill_density", "Infill density", "%", 0, 100),
    choice("Strength", "sparse_infill_pattern", "Infill pattern", ("grid", "Grid"), ("gyroid", "Gyroid"), ("cubic", "Cubic"),
           ("line", "Rectilinear"), ("triangles", "Triangles"), ("tri-hexagon", "Tri-hexagon"), ("honeycomb", "Honeycomb"), ("adaptivecubic", "Adaptive cubic")),
    choice("Support", "enable_support", "Generate support", ("1", "On"), ("0", "Off")),
    choice("Support", "support_type", "Support type", ("normal(auto)", "Normal (automatic)"), ("tree(auto)", "Tree (automatic)"),
           ("normal(manual)", "Normal (painted)"), ("tree(manual)", "Tree (painted)")),
    number("Support", "support_threshold_angle", "Overhang threshold", "°", 0, 90, True),
    number("Support", "support_top_z_distance", "Top Z distance", "mm", 0, 2),
    choice("Adhesion", "brim_type", "Brim type", ("auto_brim", "Auto"), ("no_brim", "None"), ("outer_only", "Outer"),
           ("inner_only", "Inner"), ("outer_and_inner", "Outer and inner")),
    number("Adhesion", "brim_width", "Brim width", "mm", 0, 30),
    number("Adhesion", "skirt_loops", "Skirt loops", "", 0, 10, True),
    number("Adhesion", "skirt_distance", "Skirt distance", "mm", 0, 30),
    number("Adhesion", "raft_layers", "Raft layers", "", 0, 10, True),
    number("Speed", "initial_layer_speed", "First layer", "mm/s", 1, 150),
    number("Speed", "outer_wall_speed", "Outer wall", "mm/s", 1, 300),
    number("Speed", "inner_wall_speed", "Inner wall", "mm/s", 1, 500),
    number("Speed", "sparse_infill_speed", "Infill", "mm/s", 1, 500),
    number("Speed", "top_surface_speed", "Top surface", "mm/s", 1, 300),
    number("Speed", "travel_speed", "Travel", "mm/s", 1, 500),
]
SETTINGS_BY_KEY = {item["key"]: item for item in SETTINGS}


def parse_settings(raw):
    if not raw:
        return {}
    if len(raw) > 4096:
        raise ValueError("Slicer settings are too large")
    try:
        values = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError("Invalid slicer settings") from None
    if not isinstance(values, dict):
        raise ValueError("Slicer settings must be an object")
    for key, value in values.items():
        spec = SETTINGS_BY_KEY.get(key)
        if not spec or not isinstance(value, str) or len(value) > 32:
            raise ValueError("Unsupported slicer setting")
        if spec["type"] == "choice":
            if value not in {option["value"] for option in spec["options"]}:
                raise ValueError(f"Invalid {spec['label']}")
        else:
            pattern = r"[0-9]+" if spec["type"] == "integer" else r"(?:[0-9]+(?:\.[0-9]{1,3})?|\.[0-9]{1,3})"
            if not re.fullmatch(pattern, value) or not spec["min"] <= float(value) <= spec["max"]:
                raise ValueError(f"{spec['label']} must be between {spec['min']} and {spec['max']} {spec['unit']}".strip())
    return values


def check_setting_scope(data, settings, target):
    if not settings:
        return
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = {name.lower(): name for name in z.namelist()}
        if "metadata/slic3r_pe_model.config" in names:
            raise RuntimeError("This model has third-party object settings that can't be checked. Reset the advanced settings or edit it in Bambu Studio.")
        try:
            model = ET.fromstring(z.read(names["metadata/model_settings.config"]))
        except KeyError:
            model = None
        except ET.ParseError:
            raise RuntimeError("Couldn't check the model's per-object settings") from None
        conflicts = set()
        if model is not None:
            for obj in model.iter():
                if obj.tag.split("}")[-1] not in ("object", "part", "volume"):
                    continue
                conflicts.update(node.get("key") for node in obj.iter()
                                 if node.tag.split("}")[-1] == "metadata" and node.get("key") in settings)
        if "layer_height" in settings and "metadata/layer_heights_profile.txt" in names:
            conflicts.add("layer_height")
        if "metadata/layer_config_ranges.xml" in names:
            try:
                ranges = ET.fromstring(z.read(names["metadata/layer_config_ranges.xml"]))
            except ET.ParseError:
                raise RuntimeError("Couldn't check the model's per-layer settings") from None
            conflicts.update(node.get("opt_key") for node in ranges.iter() if node.get("opt_key") in settings)
        if conflicts:
            labels = ", ".join(SETTINGS_BY_KEY[key]["label"] for key in sorted(conflicts))
            raise RuntimeError(f"This model has per-object settings for {labels}. Reset those changes or edit the model in Bambu Studio.")
        layer_keys = {"layer_height", "initial_layer_print_height"} & settings.keys()
        if layer_keys:
            cfg = json.loads(z.read("Metadata/project_settings.config"))
            machine = flatten_preset(PROFILES, target or cfg.get("printer_settings_id", ""))
            for inc in machine.get("include", []):
                try:
                    with open(preset_path(PROFILES, inc) or os.devnull) as f:
                        machine.update({k: v for k, v in json.load(f).items() if k in ("nozzle_diameter", "min_layer_height", "max_layer_height")})
                except (OSError, ValueError):
                    pass
            if not target or target == cfg.get("printer_settings_id"):
                for key in ("nozzle_diameter", "min_layer_height", "max_layer_height"):
                    if not machine.get(key) and key in cfg:
                        machine[key] = cfg[key]
            def numbers(key):
                raw = machine.get(key, [])
                return [float(v) for v in (raw if isinstance(raw, list) else [raw])
                        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(v)) and float(v) > 0]
            sizes = numbers("nozzle_diameter")
            if not sizes:
                raise RuntimeError("Couldn't determine the printer's nozzle size for the chosen layer height")
            minimum = max(numbers("min_layer_height"), default=0)
            maximum = min([min(sizes) * 0.8, *numbers("max_layer_height")])
            for key in layer_keys:
                if float(settings[key]) < minimum - 1e-9 or float(settings[key]) > maximum + 1e-9:
                    raise RuntimeError(f"{SETTINGS_BY_KEY[key]['label']} must be between {minimum:g} and {maximum:g} mm for this nozzle")


def check_applied_settings(data, settings):
    if not settings:
        return
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            cfg = json.loads(z.read("Metadata/project_settings.config"))
        for key, wanted in settings.items():
            actual = cfg.get(key)
            values = actual if isinstance(actual, list) else [actual]
            if not values or any(value is None for value in values):
                raise ValueError(key)
            if SETTINGS_BY_KEY[key]["type"] == "choice":
                matches = all(str(value) == wanted for value in values)
            else:
                matches = all(math.isclose(float(str(value).removesuffix("%")), float(wanted), abs_tol=1e-6) for value in values)
            if not matches:
                raise ValueError(key)
    except (KeyError, ValueError, TypeError, zipfile.BadZipFile):
        raise RuntimeError("The slicer did not apply all the requested settings") from None


def engines() -> list:
    """The installed slicers, the default first."""
    found = [{"id": "bambu", "name": "Bambu Studio", "version": VERSION}]
    if orca.version():
        found.append({"id": "orca", "name": orca.NAME, "version": orca.version()})
    return found


def version():
    try:
        out = subprocess.run([BAMBU, "--help"], capture_output=True, text=True, timeout=60).stdout
        m = re.search(r"BambuStudio[- ]?(\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else "unknown"
    except Exception as e:  # noqa: BLE001 - reported to the caller
        return f"unavailable: {e}"


BBL = os.path.join(os.path.dirname(BAMBU), "resources", "profiles", "BBL")
PROFILES = os.path.join(BBL, "machine")
GCODE_KEYS = ("machine_start_gcode", "machine_end_gcode", "change_filament_gcode", "layer_change_gcode", "time_lapse_gcode")
PRESET_META = frozenset({"name", "inherits", "from", "instantiation", "setting_id", "type", "include", "renamed_from",
                         "compatible_printers", "compatible_printers_condition", "filament_id"})
BLOCKED_OPTIONS = frozenset({"post_process", "filename_format", "gcode_substitutions"})


def preset_path(folder: str, name: str):
    """The path of Bambu Studio preset [name] in [folder], or None if there's no such preset. Names come from uploaded
    projects and query strings, so anything that isn't a plain file name in that folder is refused."""
    if not name or name != os.path.basename(name) or name.startswith(".") or "\0" in name:
        return None
    path = os.path.join(folder, f"{name}.json")
    return path if os.path.isfile(path) else None


def check_zip(data: bytes):
    """Refuses a project that would unpack to more than [MAX_UNZIPPED] bytes or [MAX_ENTRIES] files."""
    infos = zipfile.ZipFile(io.BytesIO(data)).infolist()
    if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_UNZIPPED:
        raise RuntimeError("That project unpacks to too much data to slice safely")


def system_gcodes(machine: str) -> dict:
    """The custom G-codes of a Bambu system printer preset ("Bambu Lab X1 Carbon 0.4 nozzle"), following its includes
    (newer presets keep them in separate template files, which the command line doesn't read)."""
    out = {}
    path = preset_path(PROFILES, machine)
    if not path:
        return out
    try:
        with open(path) as f:
            d = json.load(f)
        for inc in d.get("include", []):
            with open(preset_path(PROFILES, inc) or os.devnull) as f:
                out.update({k: v for k, v in json.load(f).items() if k in GCODE_KEYS})
        out.update({k: v for k, v in d.items() if k in GCODE_KEYS and v})
    except (OSError, ValueError):
        pass
    return out


def flatten_preset(folder: str, name: str, depth: int = 0) -> dict:
    """A preset with its whole `inherits` chain merged in (Bambu Studio's command line leaves values such as the
    filament's density unresolved when a user preset points at a system one)."""
    path = preset_path(folder, name)
    if not path or depth > 6:
        return {}
    with open(path) as f:
        d = json.load(f)
    merged = flatten_preset(folder, d.get("inherits", ""), depth + 1)
    merged.update({k: v for k, v in d.items() if k != "inherits"})
    return merged


def flatten_preset_full(folder: str, name: str, depth: int = 0) -> dict:
    """A preset with both its `inherits` chain and `include` templates merged in."""
    path = preset_path(folder, name)
    if not path or depth > 6:
        return {}
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    merged = flatten_preset_full(folder, d.get("inherits", ""), depth + 1)
    for inc in d.get("include", []) if isinstance(d.get("include"), list) else []:
        if isinstance(inc, str):
            merged.update({k: v for k, v in flatten_preset_full(folder, inc, depth + 1).items() if k not in ("name", "instantiation")})
    merged.update({k: v for k, v in d.items() if k not in ("inherits", "include")})
    return merged


def complete_project_settings(cfg: dict) -> dict:
    """Backfills missing base preset keys in minimal/hand-crafted Bambu 3MF projects (which name presets but omit
    required keys like nozzle_diameter, printable_height or filament_ids, crashing Bambu Studio's CLI)."""
    machine_name = cfg.get("printer_settings_id") if isinstance(cfg.get("printer_settings_id"), str) else ""
    if not machine_name or not preset_path(PROFILES, machine_name):
        return cfg
    raw_filaments = cfg.get("filament_settings_id")
    filament_names = [f if isinstance(f, str) else "" for f in raw_filaments] if isinstance(raw_filaments, list) else []
    incomplete = ("nozzle_diameter" not in cfg or "printable_height" not in cfg or "printable_area" not in cfg
                  or (bool(filament_names) and "filament_ids" not in cfg))
    if not incomplete:
        return cfg
    merged = {}
    machine = flatten_preset_full(PROFILES, machine_name)
    merged.update({k: v for k, v in machine.items() if k not in PRESET_META and k not in BLOCKED_OPTIONS})
    process_name = cfg.get("print_settings_id") if isinstance(cfg.get("print_settings_id"), str) and cfg.get("print_settings_id") else machine.get("default_print_profile", "")
    process = flatten_preset_full(os.path.join(BBL, "process"), process_name) if isinstance(process_name, str) and process_name else {}
    merged.update({k: v for k, v in process.items() if k not in PRESET_META and k not in BLOCKED_OPTIONS})
    filaments = [flatten_preset_full(os.path.join(BBL, "filament"), name) if name else {} for name in filament_names]
    if any(filaments):
        keys = []
        seen = set()
        for f in filaments:
            for k in f:
                if k not in PRESET_META and k not in BLOCKED_OPTIONS and k not in seen:
                    seen.add(k)
                    keys.append(k)
        for k in keys:
            sample = next((f[k] for f in filaments if f.get(k) is not None), None)
            if sample is None:
                continue
            if isinstance(sample, list):
                fallback = next((item for item in sample if item is not None), "")
                vals = []
                for f in filaments:
                    v = f.get(k)
                    if isinstance(v, list):
                        vals.append(next((item for item in v if item is not None), fallback))
                    elif v is None:
                        vals.append(fallback)
                    else:
                        vals.append(v)
                merged[k] = vals
            else:
                merged[k] = sample
        merged["filament_ids"] = [f.get("filament_id", "") if isinstance(f.get("filament_id"), str) else "" for f in filaments]
    merged.update(cfg)
    if "different_settings_to_system" not in cfg and process:
        diffs = sorted(k for k in cfg if k not in PRESET_META and k not in BLOCKED_OPTIONS and k in process and cfg[k] != process[k])
        if diffs:
            merged["different_settings_to_system"] = [";".join(diffs), *("" for _ in range(len(filament_names) + 1))]
    still_missing = [k for k in ("nozzle_diameter", "printable_height", "printable_area") if k not in merged]
    if still_missing:
        print(f"Warning: project settings for '{machine_name}' still missing {', '.join(still_missing)} after backfill")
    return merged


def filament_presets(folder: str = "") -> dict:
    """The filament presets by name in [folder] (Bambu Studio's own unless given), as they are in its folders (some brands and
    the P1P have their own)."""
    presets = {}
    folder = folder or os.path.join(BBL, "filament")
    for path in glob.glob(os.path.join(glob.escape(folder), "**", "*.json"), recursive=True):
        name = os.path.basename(path)[:-5]
        if name.startswith("pandy "):
            continue  # written here for an earlier slice
        try:
            with open(path) as f:
                preset = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(preset, dict):
            presets[name] = preset
    return presets


def resolved_filament(presets: dict, name: str, depth: int = 0) -> dict:
    """Filament preset [name] of [presets] as Bambu Studio reads it: the `inherits` chain first, then its `include` templates
    (the values of printers with two nozzles), then its own keys."""
    own = presets.get(name)
    if own is None or depth > 8:
        return {}
    merged = resolved_filament(presets, own.get("inherits", ""), depth + 1)
    for include in own.get("include") or []:
        merged.update({k: v for k, v in resolved_filament(presets, include, depth + 1).items() if k not in PRESET_META})
    return {**merged, **{k: v for k, v in own.items() if k not in ("inherits", "include")}}


def alike(a: str, b: str) -> bool:
    """Whether [a] and [b] name one material; a support filament ("PLA-S") counts as its own, which its preset names ("PLA")."""
    return a.strip().upper().removesuffix("-S") == b.strip().upper().removesuffix("-S")


def spool_preset(machine: str, kind: str, filament_id: str = "", folder: str = "", slicer: str = "Bambu Studio") -> dict:
    """The preset for a loaded spool on the printer [machine], its inherited values merged in: the very filament the
    printer names ([filament_id], "GFG99") unless it is one of another material, else the generic one of its material [kind]
    ("PETG"), else Bambu's. Raises when there is none: another material's temperatures must never stand in for it."""
    presets = filament_presets(folder)
    offered = [resolved_filament(presets, name) for name in sorted(presets)
               if presets[name].get("instantiation") == "true" and machine in (presets[name].get("compatible_printers") or [])]
    if filament_id:
        for preset in offered:
            if preset.get("filament_id") == filament_id and alike((preset.get("filament_type") or [""])[0], kind):
                return preset
    same = [p for p in offered if ((p.get("filament_type") or [""])[0]).upper() == kind.upper() and "support" not in p["name"].lower()]
    for start in (f"Generic {kind}", f"Bambu {kind} Basic", f"Bambu {kind}"):
        for preset in same:
            if preset["name"].split(" @", 1)[0].upper() == start.upper():
                return preset
    if same:
        return next((p for p in same if p["name"].startswith("Generic ")), same[0])
    raise RuntimeError(f"{slicer} has no {kind} settings for the {machine}")


def write_filament(preset: dict, color: str, name: str) -> str:
    """Writes the merged filament [preset] as [name] next to Bambu Studio's own, as it finds presets by name; [color]
    ("#RRGGBB") replaces its colour. Returns the file's path."""
    d = {**preset, "name": name, "from": "User", "setting_id": ""}
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", color or ""):
        d["filament_colour"] = [color.upper()]
    path = os.path.join(BBL, "filament", f"{name}.json")
    with open(path, "w") as f:
        json.dump(d, f)
    return path


def bare_filament(filament_type: str, color: str, suffix: str, target: str) -> str:
    """The preset file for a plain model's filament: [filament_type] ("PETG") as Bambu Basic, Bambu or Generic filament
    for the printer [target] (" @BBL X1C"), Bambu PLA Basic when no type is given; [color] ("#RRGGBB") replaces its colour."""
    folder = os.path.join(BBL, "filament")
    kind = re.sub(r"[^A-Za-z0-9+\- ]", "", filament_type or "").strip()
    candidates = [f"Bambu {kind} Basic @{suffix}", f"Bambu {kind} @{suffix}", f"Generic {kind} @{suffix}"] if kind else [f"Bambu PLA Basic @{suffix}"]
    chosen = next((name for name in candidates if preset_path(folder, name)), None)
    preset = flatten_preset(folder, chosen) if chosen else spool_preset(target, kind or "PLA")
    print(f"Plain model: filament {chosen or preset.get('name')}")
    return write_filament(preset, color, "pandy filament")


def parse_filaments(raw: str) -> list:
    """The `filaments` parameter, checked: per project filament None or {"type", "id", "color"}. Raises ValueError."""
    if not raw:
        return []
    try:
        entries = json.loads(raw) if len(raw) <= 8192 else None
    except (ValueError, RecursionError):
        entries = None
    if not isinstance(entries, list) or len(entries) > 32:  # more and X-Pandy-Result can't list them all
        raise ValueError("filaments must be a list with one entry per project filament")
    checked = []
    for entry in entries:
        if entry is None:
            checked.append(None)
            continue
        if not isinstance(entry, dict) or not set(entry) <= {"type", "id", "color"} or not all(isinstance(v, str) for v in entry.values()):
            raise ValueError("Each of filaments must be null or have a type, an id and a color")
        kind, filament_id, color = entry.get("type", "").strip(), entry.get("id", "").strip(), entry.get("color", "")
        if not re.fullmatch(r"[A-Za-z0-9+\- ]{1,40}", kind) or not re.fullmatch(r"[A-Za-z0-9_\-]{0,40}", filament_id) \
                or not re.fullmatch(r"(#[0-9A-Fa-f]{6})?", color):
            raise ValueError("A filament has an invalid type, id or color")
        checked.append({"type": kind, "id": filament_id, "color": color.upper()})
    return checked if any(checked) else []


def system_printer(cfg: dict) -> str:
    """The system printer preset a project is for: its own one, or for a designer's ("My X1C") that of its model and nozzle."""
    name = cfg.get("printer_settings_id", "")
    if preset_path(PROFILES, name):
        return name
    system = f"{cfg.get('printer_model', '')} {cfg.get('printer_variant', '')} nozzle"
    if not preset_path(PROFILES, system):
        raise RuntimeError(f"Bambu Studio doesn't know the project's printer {name}; choose the printer to slice for")
    return system


def same_filament(cfg: dict, i: int, spool: dict) -> bool:
    """Whether the [spool] is surely the project's filament [i]: the same filament ID, and the same material."""
    ids, kinds = cfg.get("filament_ids") or [], cfg.get("filament_type") or []
    return i < len(ids) and i < len(kinds) and spool["id"] == ids[i] != "" and spool["type"].upper() == str(kinds[i]).upper()


def replace_filaments(cfg: dict, args: list, machine: str, wanted: list):
    """[args] with the project's filaments replaced by the [wanted] spools' presets for [machine]; the others stay as they
    are. Returns (args, applied), where applied lists the presets used."""
    count = len(cfg.get("filament_settings_id") or [])
    if len(wanted) != count:
        raise RuntimeError(f"The project has {count} filaments, but {len(wanted)} were chosen")
    args = list(args)
    files = [""] * count  # an empty name keeps the project's own filament
    if "--load-filaments" in args:
        at = args.index("--load-filaments")
        files = args[at + 1].split(";")
        del args[at:at + 2]
    applied = []
    for i, spool in enumerate(wanted):
        if spool is None:
            applied.append(None)
            if files[i]:
                # A converted filament is loaded from Bambu's file, which only names its parent. Bambu Studio wouldn't see
                # its filament ID there, which the purge volumes go by, so it is written out in full.
                kept = resolved_filament(filament_presets(), os.path.basename(files[i]).removesuffix(".json"))
                files[i] = write_filament(kept, "", f"pandy kept filament {i + 1}") if kept else files[i]
            continue
        preset = spool_preset(machine, spool["type"], spool["id"])
        files[i] = write_filament(preset, spool["color"], f"pandy filament {i + 1}")
        applied.append({**spool, "preset": preset["name"]})
    print(f"Filaments chosen for this print: {[a and a['preset'] for a in applied]}")
    args += ["--load-filaments", ";".join(files)]
    # Bambu Studio keeps the project's purge volumes unless it is told the colours. They are the designer's for those very
    # filaments: another colour, or a spool that isn't surely the same filament, needs new ones.
    # A colour the project leaves empty may come from the chosen spool: Bambu Studio needs one for every filament.
    before = cfg.get("filament_colour") or []
    before = [before[i] if i < len(before) else "" for i in range(count)]
    after = [(spool and spool["color"]) or old for spool, old in zip(wanted, before)]
    if count > 1 and all(after):
        if [c[:7].upper() for c in after] != [c[:7].upper() for c in before] \
                or any(spool and not same_filament(cfg, i, spool) for i, spool in enumerate(wanted)):
            args.append(f"--filament-colour={';'.join(after)}")
    return args, applied


def keep_prime_tower(cfg: dict, args: list) -> list:
    """[args] that also tell Bambu Studio the project's prime tower choice when they load filaments: converted or replaced
    ones otherwise switch the tower off. One filament has a tower too, for a smooth time-lapse."""
    tower = cfg.get("enable_prime_tower")
    return [*args, f"--enable-prime-tower={tower}"] if "--load-filaments" in args and tower in ("0", "1") else args


def check_applied_filaments(sliced: bytes, applied: list):
    """Raises unless the slicer really sliced with every replaced filament's preset."""
    if not any(applied):
        return
    try:
        cfg = json.loads(zipfile.ZipFile(io.BytesIO(sliced)).read("Metadata/project_settings.config"))
        used = cfg.get("filament_settings_id")
    except (KeyError, ValueError, AttributeError):
        used = None
    if not isinstance(used, list) or len(used) != len(applied) \
            or any(a and used[i] != f"pandy filament {i + 1}" for i, a in enumerate(applied)):
        raise RuntimeError("The slicer didn't use the chosen filament's settings")


def conversion(data: bytes, target: str, filament_type: str = "", filament_color: str = ""):
    """Bambu Studio command-line arguments that re-target a project to the printer preset [target] ("Bambu Lab X1
    Carbon 0.4 nozzle"), the way Studio's printer switch does: the target's printer preset (its G-code templates
    merged in), the target's version of the project's process preset with the designer's changed settings applied on
    top, and the target's versions of the filament presets when they all exist. Returns (args, from_printer) or
    ([], None) when the project is already for [target]."""
    cfg = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("Metadata/project_settings.config"))
    source = cfg.get("printer_settings_id", "")
    if not target or source == target:
        return [], None
    path = preset_path(PROFILES, target)
    if not path:
        raise RuntimeError(f"Bambu Studio has no printer preset called {target}")
    # Dual-nozzle printers (H2D) keep extruder_type, default_print_profile and more in a parent preset.
    machine = flatten_preset(PROFILES, target)
    for inc in machine.pop("include", []):
        with open(preset_path(PROFILES, inc) or os.devnull) as f:
            machine.update({k: v for k, v in json.load(f).items() if k not in ("name", "instantiation")})
    # Presets are found by name inside Bambu Studio's profile folders, so the merged ones are written there.
    machine_file = os.path.join(PROFILES, f"pandy {target}.json")
    with open(machine_file, "w") as f:
        json.dump(machine, f)
    default_process = machine.get("default_print_profile", "")
    suffix = default_process.split(" @", 1)[1] if " @" in default_process else ""
    base = cfg.get("print_settings_id", "").split(" @", 1)[0]
    process_name = f"{base} @{suffix}" if os.path.exists(os.path.join(BBL, "process", f"{base} @{suffix}.json")) else default_process
    changed = [k for k in (cfg.get("different_settings_to_system") or [""])[0].split(";") if k and k in cfg]
    process = {"type": "process", "from": "User", "name": "pandy process", "inherits": process_name, "print_settings_id": "pandy process",
               "compatible_printers": [target],
               **{k: cfg[k] for k in changed}}
    if not source and cfg.get("curr_bed_type"):
        process["curr_bed_type"] = cfg["curr_bed_type"]  # a plain model: the build plate the user chose (the preset's would win)
    process_file = os.path.join(BBL, "process", "pandy process.json")
    with open(process_file, "w") as f:
        json.dump(process, f)
    args = ["--load-settings", f"{machine_file};{process_file}"]
    filaments = [f.split(" @", 1)[0] + f" @{suffix}" for f in cfg.get("filament_settings_id", [])]
    if not filaments:
        # A plain model (no project) has no filament, and Bambu Studio crashes without one: it gets the chosen filament
        # type (Bambu's own preset for it, else a generic one, else Bambu PLA Basic) in the chosen colour.
        files = [bare_filament(filament_type, filament_color, suffix, target)]
    else:
        files = [os.path.join(BBL, "filament", f"{f}.json") for f in filaments]
    if files and all(os.path.exists(f) for f in files):
        args += ["--load-filaments", ";".join(files)]
    print(f"Converting from {source} to {target}: process {process_name} + {changed}, filaments {'converted' if '--load-filaments' in args else 'kept'}")
    return args, source


def heal(data: bytes) -> bytes:
    """Backfills minimal project settings and replaces a project's printer G-codes (start, end, filament change…)
    with its system printer preset's. A project from the internet is untrusted, and these templates run as-is on the
    printer; projects built on the command line or by scripts also miss base settings or start G-code, and printing
    without start G-code skips homing, leveling and the purge line. Projects on a printer preset Bambu Studio doesn't
    have keep theirs, and [check_safe] still checks the result."""
    z = zipfile.ZipFile(io.BytesIO(data))
    try:
        cfg = json.loads(z.read("Metadata/project_settings.config"))
    except (KeyError, ValueError):
        return data
    if not isinstance(cfg, dict):
        return data
    updated = complete_project_settings(cfg)
    if updated != cfg:
        print(f"Backfilled missing base settings for '{updated.get('printer_settings_id')}'")
    fill = system_gcodes(updated.get("printer_settings_id", ""))
    changed = {k: fill[k] for k in GCODE_KEYS if fill.get(k) and updated.get(k) != fill[k]}
    if changed:
        print(f"Used the system {', '.join(changed)} of '{updated.get('printer_settings_id')}'")
        updated = {**updated, **changed}
    if updated == cfg:
        return data
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for info in z.infolist():
            body = json.dumps(updated, indent=4).encode() if info.filename == "Metadata/project_settings.config" else z.read(info.filename)
            out.writestr(info, body)
    return buf.getvalue()


BED_TYPE_LABELS = {
    "cool_plate": "Cool Plate",
    "eng_plate": "Engineering Plate",
    "hot_plate": "High Temp Plate",
    "textured_plate": "Textured PEI Plate",
    "supertack_plate": "Supertack Plate",
}


def set_bed_type(data: bytes, plate: int, bed_type: str) -> bytes:
    """Writes the selected Bambu bed enum into the requested plate before Bambu Studio slices it."""
    label = BED_TYPE_LABELS.get((bed_type or "").lower())
    if not label:
        return data
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        source = z.read("Metadata/model_settings.config").decode()
    except (KeyError, UnicodeDecodeError, zipfile.BadZipFile):
        return data

    def plate_block(match):
        block = match.group(0)
        m = re.search(r'<metadata\b(?=[^>]*\bkey=["\']plater_id["\'])(?=[^>]*\bvalue=["\'](\d+)["\'])[^>]*/>', block)
        if not m or (plate != 0 and int(m.group(1)) != plate):
            return block
        updated = block
        changed = False
        for key in ("curr_bed_type", "bed_type"):
            updated, count = re.subn(rf'<metadata\b(?=[^>]*\bkey=["\']{key}["\'])(?=[^>]*\bvalue=["\'][^"\']*["\'])[^>]*/>', f'<metadata key="{key}" value="{label}"/>', updated, count=1)
            changed |= count > 0
        if not changed:
            value = f'<metadata key="bed_type" value="{label}"/>'
            updated = block.replace("</plate>", value + "\n</plate>", 1)
        return updated

    updated = re.sub(r"<plate\b[^>]*>.*?</plate>", plate_block, source, flags=re.DOTALL)
    if updated == source:
        return data
    project_settings = None
    try:
        cfg = json.loads(z.read("Metadata/project_settings.config").decode())
        if isinstance(cfg, dict):
            cfg["curr_bed_type"] = label
            project_settings = json.dumps(cfg, indent=4).encode()
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as result:
        for info in z.infolist():
            body = updated.encode() if info.filename == "Metadata/model_settings.config" else project_settings if info.filename == "Metadata/project_settings.config" and project_settings is not None else z.read(info.filename)
            result.writestr(info, body)
    return out.getvalue()


# Also with spaces or a line number in front, leading zeros and in lower case, which printers read as well. M620.1 and
# M620.10 flush at T.
TEMPERATURE = re.compile(r"^[ \t]*(?:N[0-9]+[ \t]*)?M0*((?:10[49]|14[01]|19[01])(?:\.[0-9]+)?|620\.0*10?)(?![0-9])([^;*\n]*)", re.M | re.I)
# A letter with a plain number or none, as slicers write them.
WORD = re.compile(r"[A-Za-z]([+-]?[0-9]+(?:\.[0-9]*)?)?")
LIMITS = {"M104": MAX_NOZZLE, "M109": MAX_NOZZLE, "M140": MAX_BED, "M190": MAX_BED, "M141": MAX_CHAMBER, "M191": MAX_CHAMBER,
          "M620.1": MAX_NOZZLE, "M620.10": MAX_NOZZLE}


def check_safe(sliced: bytes):
    """Refuses a sliced file whose plates lack Bambu's printer start sequence (homing, leveling, purge line,
    calibrations), recognised by its G29 and M1002 commands: a placeholder start G-code makes the printer go straight
    to the first layer. Also refuses nozzle, bed or chamber temperatures above any Bambu printer's limits, and any move
    that would drive the toolhead into what is already printed (sequence.py: objects printed one after another), and anything
    printed where the prime tower prints."""
    z = zipfile.ZipFile(io.BytesIO(sliced))
    if not any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in z.namelist()):
        raise RuntimeError("The slicer returned a file without a sliced plate, so there is nothing to print")
    for n in z.namelist():
        if re.fullmatch(r"Metadata/plate_\d+\.gcode", n):
            g = z.read(n).decode(errors="replace")
            if "\r" in g:  # ends a line alone, too
                g = g.replace("\r\n", "\n").replace("\r", "\n")
            first = g.find("; CHANGE_LAYER")
            head = g[:first if first > 0 else len(g)]
            # Bambu indents some start sequences (every G28 of the X2D's), so leading spaces are allowed.
            # G29.1 only shifts the height and G29.2 only switches the leveling mesh: neither levels the bed.
            if not (re.search(r"^[ \t]*G28(?![\d.])", head, re.M) and re.search(r"^[ \t]*(G29|M1002)(?![\d.])", head, re.M)):
                raise RuntimeError("The sliced file lacks the printer's start sequence (homing, bed leveling, purge "
                                   "line), so it isn't safe to print. The profile is missing its printer settings.")
            for m in TEMPERATURE.finditer(g):
                command = sequence.canonical("M" + m.group(1))
                limit = LIMITS.get(command) or LIMITS[command.split(".")[0]]  # M109.1 is an M109
                letters = "Tt" if command.startswith("M620") else "SsRr"  # R is the S that also waits for cooling
                rest = m.group(2)
                # "M104S400", "T0S400", "S 400" or "S4e2": who knows what a printer reads. A bare S sets none.
                if rest and not rest[0].isspace() or not all(map(WORD.fullmatch, rest.split())):
                    raise RuntimeError(f"The sliced file sets {command} to a temperature Pandy Slicer can't read, so it isn't "
                                       "safe to print.")
                for word in rest.split():  # of several a printer may take any
                    if word[0] in letters and len(word) > 1 and float(word[1:]) > limit:
                        raise RuntimeError(f"The sliced file sets {command} {word.upper()}, beyond the printer's limit, "
                                           "so it isn't safe to print.")
            collisions = sequence.problems(g)
            if collisions:
                raise RuntimeError(f"The sliced file would drive the toolhead into what it has printed, so it isn't safe "
                                   f"to print ({n}, {collisions[0]})")
            listed = n.removesuffix(".gcode") + ".json"
            tower = sequence.in_tower(z.read(listed) if listed in z.namelist() else None, g)
            if tower:
                raise RuntimeError(f"The sliced file isn't safe to print: {tower}")


def bare_model(data: bytes) -> bool:
    """Whether [data] is a plain 3MF with just geometry (an STL wrapped by Pandy, or a Thingiverse/Printables 3MF)."""
    return "Metadata/project_settings.config" not in zipfile.ZipFile(io.BytesIO(data)).namelist()


def usual_plate(data: bytes, target: str):
    """For a plain model whose plate nobody chose: the slicers would take the Cool Plate or the High Temp Plate instead of
    [target]'s usual one. Returns (data, &bed_type= code). The file's own choice stays: plates that name none get the usual
    one written in, and the code is "" unless the file has no plates at all (or the profiles don't say)."""
    path = preset_path(os.path.join(BBL, "machine"), target.rsplit(" ", 2)[0])  # the name is the request's
    if not path:
        return data, ""
    try:
        with open(path, encoding="utf-8") as f:
            profile = json.load(f)
    except (OSError, ValueError):
        return data, ""
    usual = profile.get("default_bed_type") if isinstance(profile, dict) else None
    code = next((code for code, label in BED_TYPE_LABELS.items() if label == usual), "")
    if not code:
        return data, ""
    z = zipfile.ZipFile(io.BytesIO(data))
    name = next((n for n in z.namelist() if n.lower() == "metadata/model_settings.config"), None)
    if not name:
        return data, code
    try:
        root = ET.fromstring(z.read(name))
    except (ET.ParseError, LookupError, ValueError):
        return data, ""  # the slicer says what's wrong with it
    plates = root.findall("plate")
    if not plates:
        return data, code
    unnamed = [p for p in plates if not any(m.get("key") in ("bed_type", "curr_bed_type") for m in p.findall("metadata"))]
    if not unnamed:
        return data, ""
    for block in unnamed:
        ET.SubElement(block, "metadata", key="bed_type", value=usual)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as result:
        for info in z.infolist():
            result.writestr(info, ET.tostring(root, encoding="UTF-8", xml_declaration=True) if info.filename == name else z.read(info.filename))
    return out.getvalue(), ""


def as_project(data: bytes, bed_type: str = "auto") -> bytes:
    """Gives a bare model empty project settings, so the printer preset chosen with &printer= supplies every setting
    (process, filament, G-codes), and the build plate chosen with &bed_type= (see [usual_plate] without one); without a
    printer preset the result fails [check_safe]."""
    cfg = {"printer_settings_id": "", "print_settings_id": "", "filament_settings_id": []}
    if (bed_type or "").lower() in BED_TYPE_LABELS:
        cfg["curr_bed_type"] = BED_TYPE_LABELS[bed_type.lower()]
    z = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for info in z.infolist():
            out.writestr(info, z.read(info.filename))
        out.writestr("Metadata/project_settings.config", json.dumps(cfg))
    return buf.getvalue()


# What Bambu Studio warned about a plate it did slice ("It seems object … has floating regions. …"). The slice is good; the
# user decides whether to print it. result.json keeps only the last one (one object of several); each is logged at warning
# level, which the command line leaves out unless asked. Asking doesn't change the G-code.
WARNING_LOG_ARGS = ["--debug", "2"]
# A log line at that level: noise in the reason for a failed slice.
WARNING_LINE = re.compile(r"\[\d{4}-\d\d-\d\d [^\]]*\]\s*\[[^\]]*\]\s*\[warning\]")
# BambuStudio.cpp: the slicing warnings, and what Print::validate() warns about before slicing.
WARNING_MARKERS = ("found NON_CRITICAL slicing warnings: ", "got warnings: ")
MAX_WARNINGS = 20
MAX_WARNING_LENGTH = 500
# aiohttp, which carries Home Assistant's ingress, refuses a header over 8190 bytes by default, so the summary in
# X-Pandy-Result stays below that.
MAX_RESULT_HEADER = 7000


def slicer_warnings(log: str, result: dict) -> list:
    """Every warning of a finished slice, each once: result.json's first, then the logged ones in order. An object's name can
    hold line breaks, so the log can be made to show warnings that aren't real; they can't push out result.json's."""
    found = []
    plates = result.get("sliced_plates")
    for p in plates if isinstance(plates, list) else []:
        message = p.get("warning_message") if isinstance(p, dict) else None
        if isinstance(message, str):
            found.append(message)
    for line in log.splitlines():
        for marker in WARNING_MARKERS:
            if marker in line:
                found.append(line.split(marker, 1)[1])
                break
    cleaned = (w.strip()[:MAX_WARNING_LENGTH] for w in found)
    return list(dict.fromkeys(w for w in cleaned if w))[:MAX_WARNINGS]


def result_header(info: dict) -> str:
    """[info] as the X-Pandy-Result header: a header that is too long would lose the whole sliced file. The last warnings are
    left out first, but one stays: before that goes, the summary is cut to the first plate and the applied settings."""
    found = info.get("warnings") or []
    whole = {k: v for k, v in info.items() if k != "warnings"}
    short = {"plates": info.get("plates", [])[:1], **{k: v for k, v in whole.items() if k in ("engine", "applied_settings", "applied_filaments")}}
    for fewest in (min(1, len(found)), 0):
        for kept_info in (whole, short):
            for count in range(len(found), fewest - 1, -1):
                text = json.dumps({**kept_info, "warnings": found[:count]} if "warnings" in info else kept_info)
                if len(text) <= MAX_RESULT_HEADER:
                    return text
    return json.dumps({"plates": [], "warnings": found[:1]})


# The part types Bambu Studio's command line knows, which are no solid plastic. "ModelPart" and "0" are older files' solid
# parts. It prints a part of any other type as solid.
SOLID_PARTS = {"", "0", "normal_part", "ModelPart"}
BAMBU_PARTS = {"negative_part": "negative parts", "modifier_part": "modifiers", "support_blocker": "support blockers",
               "support_enforcer": "support enforcers"}
# PrusaSlicer names its parts in a file of its own, which Bambu Studio's command line doesn't read: all print as solid.
PRUSA_PARTS = {"NegativeVolume": "negative parts", "ParameterModifier": "modifiers", "SupportBlocker": "support blockers",
               "SupportEnforcer": "support enforcers"}


def part_name(kind: str) -> str:
    return BAMBU_PARTS.get(kind) or PRUSA_PARTS.get(kind) or ("seam parts" if kind.startswith("precise_seam_") else "parts of an unknown type")


def is_number(text) -> bool:
    """Whether Bambu Studio reads the id [text] as the number it starts with. Longer ones can be too big for it."""
    return bool(re.match(r"[+-]?[0-9]{1,9}(?![0-9])", text or "")) and "&" not in text


def leading_int(text) -> int:
    """The number [text] starts with, as Bambu Studio reads ids; 0 when there is none."""
    found = re.match(r"[+-]?[0-9]{1,10}", text or "")
    return int(found.group()) if found else 0


def ids_in(model: bytes, attribute: bytes):
    """The ids in every [attribute] of the root model document [model], which isn't taken apart, as it can be very big. So they
    include those in comments and the like: rather too many than one that is hidden behind them."""
    # What follows the quote is only looked at, so that a quote in a comment can't take the next one along.
    found = re.finditer(rb"\s" + attribute + rb"""\s*=\s*(?:"(?=([^"]{0,40}))|'(?=([^']{0,40})))""", model)
    return (html.unescape((m[1] or m[2] or b"").decode("utf-8", "replace")) for m in found)


def split_copies(model: bytes, objects) -> set:
    """Those of the [objects] of which Bambu Studio takes every copy but the first for solid throughout: those with several in a file
    that it (or OrcaSlicer, in its name) didn't write. [model]: the root model document."""
    head = model[:1 << 20].split(b"<resources")[0]
    # Both slicers write it just so, once, and no comments or instructions but the XML declaration: anything else there
    # could hide what the file really says.
    rest = head.removeprefix(b"\xef\xbb\xbf")
    rest = rest[6:] if rest.startswith(b"<?xml ") else rest
    if len(re.findall(rb"""["']Application["']""", head)) == 1 and b'<metadata name="Application">BambuStudio-' in head and b"<!" not in head and b"<?" not in rest:
        return set()
    return {i for i, count in Counter(i for i in map(leading_int, ids_in(model, b"objectid")) if i in objects).items() if count > 1}


def check_parts(data: bytes, plate: int):
    """Refuses a plate (0 = all) with parts that aren't solid but that Bambu Studio would print as solid plastic."""
    def each(node, *tags):  # wherever they are in the file, as Bambu Studio takes them
        return [n for n in node.iter() if n.tag.split("}")[-1] in tags]

    def meta(node, *keys):
        found = [m.get("value") or "" for m in each(node, "metadata") if m.get("key") in keys]
        return found[-1] if found else None

    # By object: its parts that Bambu Studio uses for what they are, and those it would print as solid.
    known, lost = {}, {}
    unclear = set()  # helper parts with ids that aren't numbers: it wouldn't find what they belong to
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        def read(name):
            # No further than it says it is long: one that lies about it could take up all the memory.
            with z.open(name) as file:
                return file.read(z.getinfo(name).file_size + 1)

        def config(name):
            files = [n for n in z.namelist() if f"/{n}".replace("\\", "/").lower().endswith(name[name.rindex("/"):])]
            if len(files) > 1:
                raise RuntimeError("Couldn't check the model's parts: it has two files with their settings")
            if files and files[0].replace("\\", "/").lower() != name:
                raise RuntimeError("Couldn't check the model's parts: the file with their settings is in the wrong place")
            # The biggest of thousands of real ones had 145 KB, and four levels. Without limits, a small file made for it
            # could take up all the memory or keep this busy for minutes.
            if files and z.getinfo(files[0]).file_size > 4 << 20:
                raise RuntimeError("Couldn't check the model's parts: the file with their settings is too big")
            text = read(files[0]) if files else b""
            if not text.strip():
                return ET.Element("config")
            parser = ET.XMLPullParser(("start", "end"))
            levels, root = 0, None
            try:
                for at in range(0, len(text) + (1 << 16), 1 << 16):
                    # The last piece is empty and closes it, which can still bring elements and what is wrong with them.
                    parser.feed(text[at:at + (1 << 16)]) if at < len(text) else parser.close()
                    for event, node in parser.read_events():
                        root = node if root is None else root
                        levels += 1 if event == "start" else -1
                        if levels > 5:
                            raise ValueError
            except (ET.ParseError, ValueError, LookupError):
                raise RuntimeError("Couldn't check the model's parts") from None
            return root

        def add(where, node, name):
            where.setdefault(leading_int(node.get("id")), set()).add(name)
            if not is_number(node.get("id")):
                unclear.add(name)

        settings = config("metadata/model_settings.config")
        for node in each(settings, "object"):
            for part in each(node, "part", "volume"):
                kind = meta(part, "part_type", "volume_type")  # older files; goes before the attribute
                kind = part.get("subtype", "") if kind is None else kind
                if kind not in SOLID_PARTS:
                    # One that is given by its triangles isn't found again.
                    usable = kind in BAMBU_PARTS and leading_int(part.get("lastid")) <= 0 and is_number(part.get("id"))
                    add(known if usable else lost, node, part_name(kind))
        for node in each(config("metadata/slic3r_pe_model.config"), "object"):
            for volume in each(node, "volume"):
                kind = meta(volume, "volume_type") or ("ParameterModifier" if meta(volume, "modifier") == "1" else "")
                if kind not in SOLID_PARTS:
                    add(lost, node, part_name(kind))
        if known or lost:
            models = sorted((n for n in z.namelist() if n.endswith(".model")), key=lambda n: n != "3D/3dmodel.model")
            model = read(models[0]) if models else b""
            for i in split_copies(model, known):
                lost.setdefault(i, set()).update(known[i])
            # Bambu Studio goes by this file to find the root model, whatever its case. With several, which no slicer writes, it isn't clear which one it takes.
            links = {r.get("Target", "").lstrip("/").lower() for r in config("_rels/.rels").iter() if r.get("Type", "").endswith("3dmodel")}
            names = [n.replace("\\", "/").lower() for n in z.namelist()]
            if links - {name.lower() for name in models[:1]} or any(names.count(name.lower()) > 1 for name in models[:1]):
                raise RuntimeError("Couldn't check the model's parts: it isn't clear which model is printed")
            # Only the ids that matter are kept: a file made for it can have millions.
            present, clear = set(), True
            for text in chain(ids_in(model, b"id"), ids_in(model, b"objectid")):
                clear = clear and is_number(text)
                if leading_int(text) in lost:
                    present.add(leading_int(text))
            # In UTF-16, which no slicer writes, none is found here.
            if not clear or model[:1] in (b"\xfe", b"\xff") or 0 in model[:2]:
                unclear.update(*known.values(), *lost.values())
            elif links or models[:1] == ["3D/3dmodel.model"]:  # an object that isn't in the file prints nothing
                lost = {i: names for i, names in lost.items() if i in present}
    plates, readable = {}, True
    for p in each(settings, "plate"):
        number, objects = meta(p, "plater_id"), [meta(i, "object_id") for i in each(p, "model_instance")]
        # Both slicers write plain numbers here. Others (such as with a space, or very long) may not be read as they look.
        plain = all(re.fullmatch("[0-9]{1,9}", n or "") for n in (number, *objects))
        readable = readable and plain and leading_int(number) not in plates
        plates[leading_int(number)] = {leading_int(i) for i in objects}
    # An object that no plate names counts for each: the slicer goes by where it stands. So does every object when a plate
    # can't be read for sure.
    here = plates.get(plate) if readable and plate else None
    placed = set().union(*plates.values())
    found = unclear.union(*(kinds for i, kinds in lost.items() if here is None or i in here or i not in placed))
    if found:
        raise RuntimeError(f"This plate has {', '.join(sorted(found))}, which Bambu Studio would print as solid plastic. "
                           "Slice it on a computer with the program it was made in.")


def slice_3mf(data: bytes, plate: int, target: str = "", bed_type: str = "auto", filament_type: str = "", filament_color: str = "", settings=None, filaments=None, engine: str = "bambu"):
    """Slices one plate (0 = all) with [engine] ("bambu" or "orca") and returns (sliced 3mf bytes, summary dict). Raises
    RuntimeError with the slicer's message."""
    if engine not in ("bambu", "orca"):
        raise RuntimeError("This Pandy Slicer doesn't have that slicer")
    settings = parse_settings(json.dumps(settings)) if settings else {}
    check_zip(data)
    check_parts(data, plate)
    bare = bare_model(data)
    if bare:
        if not target:
            raise RuntimeError("Choose a printer to slice a plain model for")
        chosen = bed_type
        if (bed_type or "").lower() not in BED_TYPE_LABELS:
            data, chosen = usual_plate(data, target)
        data = as_project(data, chosen)
    work = tempfile.mkdtemp(prefix="pandy-")
    try:
        src = os.path.join(work, "model.3mf")
        out_dir = os.path.join(work, "out")
        os.makedirs(out_dir)
        source = set_bed_type(data, plate, bed_type)
        check_setting_scope(source, settings, target)
        healed = heal(source)
        overrides = [f"--{key.replace('_', '-')}={value}{'%' if SETTINGS_BY_KEY[key].get('unit') == '%' else ''}" for key, value in settings.items()]
        if filaments and bare:
            raise RuntimeError("A plain model has no filaments to replace; send its filament_type instead")
        if engine == "orca":
            spool = functools.partial(spool_preset, folder=os.path.join(orca.presets_dir(), "filament"), slicer=orca.NAME)
            sliced, result, warnings, applied_filaments, converted_from = orca.slice_project(
                work, healed, plate, target, filament_type, filament_color, filaments, bare, overrides, SLICE_TIMEOUT, spool)
        else:
            with open(src, "wb") as f:
                f.write(healed)
            out = os.path.join(out_dir, "sliced.gcode.3mf")
            # --export-3mf takes a bare name: Bambu Studio puts it in --outputdir.
            extra, converted_from = conversion(healed, target, filament_type, filament_color)
            applied_filaments = []
            if filaments or "--load-filaments" in extra:
                cfg = json.loads(zipfile.ZipFile(io.BytesIO(healed)).read("Metadata/project_settings.config"))
                if filaments:
                    extra, applied_filaments = replace_filaments(cfg, extra, target or system_printer(cfg), filaments)
                extra = keep_prime_tower(cfg, extra)
            cmd = [BAMBU, *WARNING_LOG_ARGS, *extra, *overrides, *(["--arrange", "1"] if bare else []), "--slice", str(plate), "--export-3mf", "sliced.gcode.3mf", "--outputdir", out_dir, "--uptodate", src]
            # The log quotes object names from the project, so it can hold anything: a byte that isn't UTF-8 mustn't fail the slice.
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=SLICE_TIMEOUT, cwd=work)
            result = {}
            rj = os.path.join(out_dir, "result.json")
            if os.path.exists(rj):
                with open(rj) as f:
                    result = json.load(f)
            if not os.path.exists(out) or result.get("return_code", p.returncode) not in (0, None):
                lines = (p.stderr or p.stdout or "").strip().splitlines()
                msg = result.get("error_string") or ([line for line in lines if not WARNING_LINE.match(line)] or lines)[-5:]
                raise RuntimeError(f"Bambu Studio couldn't slice it: {msg}")
            with open(out, "rb") as f:
                sliced = f.read()
            warnings = slicer_warnings((p.stdout or "") + "\n" + (p.stderr or ""), result)
        sliced = keep_pictures(data, sliced)
        try:
            check_safe(sliced)
        except RuntimeError:
            raise
        except Exception as e:  # noqa: BLE001 - whatever stops the check, an unchecked file isn't handed out
            print(f"The safety check failed: {type(e).__name__}: {e}")
            raise RuntimeError("Pandy Slicer couldn't check the sliced file for collisions, so it isn't safe to print "
                               f"({type(e).__name__})") from e
        check_applied_settings(sliced, settings)
        check_applied_filaments(sliced, applied_filaments)
        info = summary(sliced, result)
        info["warnings"] = warnings
        info["engine"] = engine
        if settings:
            info["applied_settings"] = settings
        if applied_filaments:
            info["applied_filaments"] = applied_filaments
        if converted_from:
            info["converted_from"] = converted_from
        return sliced, info
    finally:
        shutil.rmtree(work, ignore_errors=True)


def keep_pictures(source: bytes, sliced: bytes) -> bytes:
    """Bambu Studio's command line can't draw plate pictures without a real screen (its OpenGL setup needs one), so the
    pictures saved in the project (MakerWorld projects have them) are copied into the sliced file when it has none."""
    src = zipfile.ZipFile(io.BytesIO(source))
    out = zipfile.ZipFile(io.BytesIO(sliced))
    have = set(out.namelist())
    pics = [n for n in src.namelist() if re.fullmatch(r"Metadata/(plate|plate_no_light|top|pick)_\d+(_small)?\.png", n) and n not in have]
    if not pics:
        return sliced
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for info in out.infolist():
            z.writestr(info, out.read(info.filename))
        for n in pics:
            z.writestr(n, src.read(n))
    return buf.getvalue()


def summary(sliced: bytes, result: dict):
    """Plates, time and filament from the sliced file's slice_info.config."""
    plates = []
    try:
        with zipfile.ZipFile(io.BytesIO(sliced)) as z:
            xml = z.read("Metadata/slice_info.config").decode()
            for p in xml.split("<plate>")[1:]:
                meta = dict(re.findall(r'<metadata key="([^"]+)" value="([^"]*)"', p))
                fil = [dict(re.findall(r'(\w+)="([^"]*)"', m)) for m in re.findall(r"<filament ([^>]*)/?>", p)]
                plates.append({"index": int(meta.get("index", 1)), "seconds": int(float(meta.get("prediction", 0) or 0)),
                               "grams": float(meta.get("weight", 0) or 0), "printer": meta.get("printer_model_id", ""),
                               "nozzle": meta.get("nozzle_diameters", ""), "filaments": fil,
                               "has_picture": f"Metadata/plate_{meta.get('index', 1)}.png" in z.namelist()})
    except Exception:  # noqa: BLE001 - the summary is a nicety
        pass
    return {"plates": plates, "bambu": {k: result.get(k) for k in ("return_code", "error_string") if k in result}}


class ImplicitFtps(ftplib.FTP_TLS):
    """FTPS on port 990 with TLS from the first byte, data connections resuming the control session (the printer insists)."""

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


def printer_context(serial: str):
    """Checks the printer's certificate against Bambu's CAs (shipped next to this file) only, and its serial."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    for c in glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs", "*.cert")):
        ctx.load_verify_locations(c)
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def _ftps(ip: str, serial: str, code: str, timeout: float, connect_timeout: float = 20):
    """A logged-in FTPS session on the printer, after checking its certificate is for [serial]."""
    ftp = ImplicitFtps(context=printer_context(serial))
    ftp.connect(ip, 990, timeout=connect_timeout)
    cn = dict(x[0] for x in ftp.sock.getpeercert()["subject"]).get("commonName", "")
    if cn.upper() != serial.upper():
        raise RuntimeError(f"That printer's certificate is for {cn}, not {serial}")
    # Connecting is quick or not at all, but the printer writes the file to its flash before it confirms the transfer,
    # which can take longer than 20 s.
    ftp.timeout = timeout
    ftp.sock.settimeout(timeout)
    ftp.login("bblp", code)
    ftp.prot_p()
    return ftp


def _stored_size(ip: str, serial: str, code: str, path: str, expected: int, tries: int = 10):
    """The size of [path] on the printer, asked over a fresh session until it is [expected] (the printer may still be
    writing it); the last size seen, or None if it couldn't be told. Gives up after RECOVERY_TIMEOUT seconds."""
    size = None
    deadline = time.monotonic() + RECOVERY_TIMEOUT
    for _ in range(tries):
        time.sleep(3)
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            ftp = _ftps(ip, serial, code, min(30, left), min(20, left))
            try:
                ftp.voidcmd("TYPE I")  # some servers refuse SIZE in the default ASCII mode
                size = ftp.size(path)
            finally:
                ftp.close()
            if size == expected:
                break
        except ftplib.all_errors as e:
            print(f"Asking the printer for the size of {path}: {type(e).__name__}: {e}")
    return size


def _remove(ftp, path: str) -> bool:
    """Delete an earlier file at [path]; False if it is still there afterwards."""
    try:
        ftp.delete(path)
    except ftplib.error_perm:  # usually there was no such file
        try:
            ftp.voidcmd("TYPE I")
            ftp.size(path)
        except ftplib.error_perm as e:
            return str(e).startswith("550")  # "no such file"; any other refusal says nothing about the file
        return False
    return True


def upload(ip: str, serial: str, code: str, name: str, data: bytes) -> str:
    path = f"/cache/{name}"
    ftp = _ftps(ip, serial, code, TRANSFER_TIMEOUT)
    # A file left by an earlier upload with the same name and size would pass the size check below although nothing
    # new was stored.
    try:
        fresh = _remove(ftp, path)
    except BaseException:
        ftp.close()
        raise
    try:
        ftp.storbinary(f"STOR {path}", io.BytesIO(data))
    except ftplib.error_perm:  # a definite refusal, nothing to check
        ftp.close()
        raise
    except ftplib.all_errors as e:  # all_errors, not just OSError: a clean close from the printer is an EOFError
        # The printer sometimes writes the whole file and then drops the session instead of confirming it. Trust the
        # file, not the confirmation: it counts only if it is there with exactly the size that was sent.
        print(f"The printer ended the transfer with {type(e).__name__}: {e}; checking what it stored")
        ftp.close()
        if not fresh:  # an old file is still there, so its size proves nothing
            raise
        size = _stored_size(ip, serial, code, path, len(data))
        if size != len(data):
            raise
        print(f"{path} is on the printer in full ({size} bytes)")
        return f"cache/{name}"
    try:
        ftp.quit()
    except ftplib.all_errors:  # the file is already there; a slow goodbye isn't a failure
        ftp.close()
    return f"cache/{name}"


def print_path(path: str, printer: str) -> str:
    """The uploaded file's [path] as the print command for [printer] (its preset or its model) needs it. The FTP root of the
    X2D and the P2S is their USB drive: they refuse the file:///sdcard/ address Pandy makes from a bare path (error
    0500-4002) and take an ftp:/// one, as Home Assistant's Bambu Lab integration sends. It sends the H3C and P3C the
    same (not tried on one). Pandy passes a path with "//" on
    unchanged."""
    return f"ftp:///{path}" if re.match(r"Bambu Lab (X2D|P2S|H3C|P3C)(?!\S)", printer) else path


def sliced_for(sliced: bytes) -> str:
    """The Bambu printer a [sliced] file is for, from its settings: its model ("Bambu Lab P2S") or, when that isn't
    named, its preset's name or the system preset a user preset comes from. "" when it doesn't say."""
    try:
        with zipfile.ZipFile(io.BytesIO(sliced)) as z:
            settings = json.loads(z.read("Metadata/project_settings.config"))
        inherits = settings.get("inherits_group", "")
        names = (settings.get("printer_model"), settings.get("printer_settings_id"),
                 # One entry per preset, the printer's last: a list, or in one string with ";" between them.
                 inherits[-1] if isinstance(inherits, list) and inherits else str(inherits).split(";")[-1])
    except (zipfile.BadZipFile, KeyError, ValueError, AttributeError):
        return ""
    return next((n for n in names if isinstance(n, str) and n.startswith("Bambu Lab ")), "")


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w .()+-]", "_", os.path.basename(name or "model")).strip() or "model"
    name = re.sub(r"(\.gcode)?\.3mf$", "", name, flags=re.I)
    return f"{name[:80]}.gcode.3mf"


def content_disposition(name: str) -> str:
    """Headers are Latin-1, so a name in another script (测试) goes in filename*, next to a plain one for old clients."""
    plain = re.sub(r"[^\x20-\x7e]", "_", name)
    return f'attachment; filename="{plain}"' + ("" if plain == name else f"; filename*=UTF-8''{quote(name, safe='')}")


class Handler(BaseHTTPRequestHandler):
    server_version = "PandySlicer/1"

    def _send(self, code, body: bytes, ctype="application/json", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    def _ingress(self):
        return self.client_address[0] == INGRESS_PROXY

    def _authorized(self):
        if self._ingress():
            return True
        if TOKEN and hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {TOKEN}".encode()):
            return True
        self._json(401, {"error": "Wrong or missing token" if TOKEN else "Set a token (PANDY_SLICER_TOKEN, or the add-on's "
                         "token option) to use the slicer without Home Assistant"})
        return False

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":  # Home Assistant's "Open web UI"
            if self._authorized():
                self._send(200, b"<!doctype html><meta name=viewport content='width=device-width'><body style='font:16px sans-serif;padding:24px'>"
                            b"<h2>Pandy Slicer is running</h2><p>Bambu Studio " + VERSION.encode() + b". Pandy finds it through Home Assistant: "
                            b"in Pandy, open a MakerWorld model and tap Print.</p>", "text/html; charset=utf-8")
        elif path == "/health":
            if self._authorized():
                found = engines()
                # plain_plates: a plain model is sliced for the chosen plate with either slicer. The app offers OrcaSlicer only then.
                self._json(200, {"ok": True, "version": VERSION, **({"engines": found, "plain_plates": True} if len(found) > 1 else {})})
        elif path == "/settings":
            if self._authorized():
                self._json(200, {"version": 1, "settings": SETTINGS, "filaments": True})  # filaments: /slice takes them
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        # Anything unexpected is answered (and logged) instead of dropping the connection, which Home Assistant's ingress shows as 502.
        try:
            self._post()
        except Exception as e:  # noqa: BLE001 - reported to the caller
            traceback.print_exc()
            try:
                self._json(500, {"error": f"The slicer failed: {type(e).__name__}: {e}"[:300]})
            except OSError:
                pass

    def _post(self):
        url = urlparse(self.path)
        if url.path != "/slice":
            return self._json(404, {"error": "Not found"})
        if not self._authorized():
            return
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if q.get("upload") == "1" and not self._ingress():
            return self._json(400, {"error": "Uploading to the printer works only through Home Assistant; without it, "
                                    "slice without upload=1 and send the file to the printer yourself"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            plate = int(q.get("plate", "1"))
        except ValueError:
            return self._json(400, {"error": "Content-Length and plate must be numbers"})
        try:
            settings = parse_settings(self.headers.get("X-Pandy-Slicer-Settings", ""))
            filaments = parse_filaments(q.get("filaments", ""))
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        engine = q.get("engine", "bambu")
        if engine != "bambu" and (engine != "orca" or not orca.version()):  # never another slicer than the one asked for
            return self._json(400, {"error": "This Pandy Slicer doesn't have that slicer"})
        if not 0 < length <= MAX_BYTES:
            return self._json(400, {"error": "Send the .3mf as the request body (up to 200 MB)"})
        # The lock comes before reading the body, so only one upload is ever held in memory.
        if not LOCK.acquire(timeout=SLICE_TIMEOUT):
            return self._json(503, {"error": "Busy slicing something else"})
        try:
            data = self.rfile.read(length)
            if not data.startswith(b"PK"):
                return self._json(400, {"error": "That isn't a 3MF file"})
            started = time.monotonic()
            args = (data, plate, q.get("printer", ""), q.get("bed_type", "auto"), q.get("filament_type", ""), q.get("filament_color", ""))
            sliced, info = slice_3mf(*args, **({"settings": settings} if settings else {}), **({"filaments": filaments} if filaments else {}),
                                   **({"engine": engine} if engine != "bambu" else {}))
            print(f"Sliced {len(data) // 1024} KiB in {time.monotonic() - started:.0f} s")
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "Slicing took too long"})
        except RuntimeError as e:
            return self._json(422, {"error": str(e)})
        except (zipfile.BadZipFile, KeyError):
            return self._json(422, {"error": "That isn't a Bambu Studio project: print a MakerWorld profile (its 3MF has the settings)"})
        finally:
            LOCK.release()
        name = safe_name(q.get("name", "model"))
        if q.get("upload") == "1":
            ip, serial, code = (self.headers.get(h, "").strip() for h in ("X-Printer-Ip", "X-Printer-Serial", "X-Printer-Code"))
            if not (ip and serial and code):
                return self._json(400, {"error": "Uploading needs X-Printer-Ip, X-Printer-Serial and X-Printer-Code"})
            try:
                path = upload(ip, serial, code, name, sliced)
            except Exception as e:  # noqa: BLE001 - reported to the app
                # Not 502: Home Assistant's and Cloudflare's proxies replace a 502's body with their own page, which hid this reason.
                print(f"Couldn't put the file on the printer at {ip}: {type(e).__name__}: {e}")
                return self._json(424, {"error": f"Couldn't put the file on the printer: {e}"})
            return self._json(200, {"path": print_path(path, q.get("printer") or sliced_for(sliced)), "name": name, "size": len(sliced), **info})
        self._send(200, sliced, "application/octet-stream",
                   {"X-Pandy-Result": result_header(info), "Content-Disposition": content_disposition(name)})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}")


class Server(ThreadingHTTPServer):
    """Closes connections beyond [MAX_CONNECTIONS] at once instead of starting a thread for each."""
    daemon_threads = True
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


if __name__ == "__main__":
    VERSION = version()
    print(f"Pandy Slicer on port {PORT}, Bambu Studio {VERSION}, "
          f"{'token on' if TOKEN else 'no token: only Home Assistant ingress is let in'}")
    Server(("0.0.0.0", PORT), Handler).serve_forever()
