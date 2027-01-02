"""OrcaSlicer for Pandy Slicer: slices a Bambu Studio project with OrcaSlicer's command line.

A MakerWorld project is made for Bambu Studio, and OrcaSlicer reads some of its settings differently or not at all. So
the project's own settings aren't handed to it. It gets OrcaSlicer's presets for the printer, process and filaments,
with the changes the designer made to Bambu's presets on top, and of the project's settings only the ones in
[PROJECT_KEYS]. What it has no setting for is reported as a warning, which Pandy asks about before printing.
"""
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
import xml.etree.ElementTree as ET

ORCA = os.environ.get("ORCA_SLICER", "/opt/orca-slicer/AppRun")
NAME = "OrcaSlicer"
# What OrcaSlicer keeps of a project's own settings: what says where things are on which plate. Nothing that it would run on
# the printer, and no process or filament value; those come from its presets and the designer's listed changes.
PROJECT_KEYS = ("version", "printer_settings_id", "print_settings_id", "filament_settings_id", "printer_model", "printer_variant",
                "printable_area", "printable_height", "bed_exclude_area", "curr_bed_type", "nozzle_diameter",
                "filament_colour", "filament_type", "flush_volumes_matrix", "flush_volumes_vector", "flush_multiplier",
                "wipe_tower_x", "wipe_tower_y")
# Choices the two slicers name differently. A value left that OrcaSlicer doesn't know makes it replace it, which refuses
# the slice.
RENAMED = {
    **{key: {"zig-zag": "rectilinear"} for key in (
        "sparse_infill_pattern", "top_surface_pattern", "bottom_surface_pattern", "internal_solid_infill_pattern",
        "ironing_pattern", "support_ironing_pattern")},
    "ensure_vertical_shell_thickness": {"enabled": "ensure_all", "partial": "ensure_moderate", "disabled": "none"},
    "support_style": {"tree_organic": "organic"},
    "draft_shield": {"limited": "disabled"},
}
# Settings of the project as a whole that Bambu Studio keeps beside the changed ones.
PROCESS_KEYS = ("print_sequence", "timelapse_type", "curr_bed_type", "enable_prime_tower")
# Never taken from a project.
BLOCKED = ("post_process", "filename_format", "gcode_substitutions")
PRESET_META = ("name", "inherits", "from", "instantiation", "setting_id", "type", "include", "renamed_from")
# What a project says about an object or part that isn't a setting.
PART_META = re.compile(r"extruder|matrix|part_type|volume_type|modifier|primitive_type|face_count|source_.*|k\d+")
# OrcaSlicer's class for what it warns about a plate it did slice; any other means it didn't do as asked.
SLICING_WARNING = "slicing_warning_non_critical"
# The move in a smooth time-lapse's G-code that ends at exactly the layer's height.
LAYER_MOVE = re.compile(r"(?m)^\s*G[0-3] .*\bZ\{layer_z\}")


def home() -> str:
    return os.path.dirname(ORCA)


def presets_dir() -> str:
    return os.path.join(home(), "pandy", "BBL")


def version() -> str:
    """OrcaSlicer's version, or "" when it isn't installed."""
    try:
        with open(os.path.join(home(), "pandy", "version")) as f:
            found = f.read().strip()
    except OSError:
        return ""
    return found if os.path.exists(ORCA) else ""


def known_settings() -> set:
    with open(os.path.join(home(), "pandy", "settings.txt")) as f:
        return set(f.read().split())


def preset_index(kind: str) -> dict:
    """OrcaSlicer's [kind] ("machine", "process" or "filament") presets by name, as paths."""
    found = {}
    for folder, _, files in os.walk(os.path.join(presets_dir(), kind)):
        found.update({f[:-5]: os.path.join(folder, f) for f in files if f.endswith(".json")})
    return found


def resolve(index: dict, name: str, depth: int = 0) -> dict:
    """Preset [name] with its `inherits` chain and `include` templates merged in; {} when there's none. Names come from
    uploaded projects, and only those listed in [index] are ever opened."""
    if name not in index or depth > 8:
        return {}
    with open(index[name], encoding="utf-8") as f:
        own = json.load(f)
    merged = resolve(index, own.get("inherits", ""), depth + 1)
    for include in own.get("include") or []:
        merged.update({k: v for k, v in resolve(index, include, depth + 1).items() if k not in PRESET_META})
    merged.update({k: v for k, v in own.items() if k not in ("inherits", "include")})
    return merged


def printer_name(cfg: dict, target: str, machines: dict) -> str:
    """The printer preset to slice for: [target], else the project's, else that of its model and nozzle (a designer's own)."""
    wanted = target or cfg.get("printer_settings_id", "")
    if wanted in machines:
        return wanted
    system = f"{cfg.get('printer_model', '')} {cfg.get('printer_variant', '')} nozzle"
    if not target and system in machines:
        return system
    raise RuntimeError(f"{NAME} has no settings for the {wanted or 'printer of this project'}. Use Bambu Studio for this print.")


def translated(key: str, value):
    names = RENAMED.get(key)
    if not names:
        return value
    if isinstance(value, list):
        return [names.get(v, v) if isinstance(v, str) else v for v in value]
    return names.get(value, value) if isinstance(value, str) else value


def changed_keys(cfg: dict, at: int) -> list:
    """The settings the designer changed in preset [at]: 0 the process, then one per filament, then the printer."""
    lists = cfg.get("different_settings_to_system")
    entry = lists[at] if isinstance(lists, list) and 0 <= at < len(lists) else ""
    return [k for k in entry.split(";") if k] if isinstance(entry, str) else []


def usable(key: str, known: set) -> bool:
    return key in known and key not in BLOCKED and "gcode" not in key


def process_preset(cfg: dict, machine: dict, processes: dict) -> tuple:
    """(name, values) of the process preset: the printer's version of the project's one, else the printer's default."""
    default = machine.get("default_print_profile", "")
    suffix = default.split(" @", 1)[1] if " @" in default else ""
    inherits = cfg.get("inherits_group")
    parent = inherits[0] if isinstance(inherits, list) and inherits and isinstance(inherits[0], str) else ""
    for base in (cfg.get("print_settings_id", ""), parent):
        name = f"{str(base).split(' @', 1)[0]} @{suffix}"
        if base and name in processes:
            return name, resolve(processes, name)
    if default in processes:
        return default, resolve(processes, default)
    raise RuntimeError(f"{NAME} has no print settings for the {machine.get('name')}")


def own_filament(name: str, machine: dict, filaments: dict) -> tuple:
    """(name, values) of this printer's version of the project's filament preset [name], or ("", {})."""
    default = machine.get("default_print_profile", "")
    suffix = default.split(" @", 1)[1] if " @" in default else ""
    base = name.split(" @", 1)[0]
    nozzle = machine.get("name", "").rsplit(" ", 2)[-2:]
    # Some printers share a process but have filament presets of their own ("@BBL P1S"), so any of the same filament will do.
    others = sorted((n for n in filaments if n.split(" @", 1)[0] == base), key=len)
    for candidate in (f"{base} @{suffix}", f"{base} @{suffix} {' '.join(nozzle)}", name, *others):
        values = resolve(filaments, candidate)
        if values and machine.get("name") in (values.get("compatible_printers") or []):
            return candidate, values
    return "", {}


def filament_at(cfg: dict, key: str, i: int, default: str = "") -> str:
    values = cfg.get(key)
    return values[i] if isinstance(values, list) and i < len(values) and isinstance(values[i], str) else default


def short(preset: str) -> str:
    """A preset's name for a message: without its printer, and not so long that it would crowd out what is said about it."""
    return str(preset).split(" @", 1)[0][:80]


def recoloured(values: dict, color: str) -> dict:
    return {**values, "filament_colour": [color.upper()], "default_filament_colour": [color.upper()]} \
        if re.fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", color or "") else values


def smooth_timelapse_move(machine: dict, process: dict) -> dict:
    """[machine] whose smooth time-lapse G-code also moves to just above the layer where the printer skips it. Orca takes the
    height from that G-code as reached and doesn't name it again, so the whole print would stay at the first layer's height
    (as in the phone add-on)."""
    gcode = machine.get("time_lapse_gcode")
    if str(process.get("timelapse_type")) != "1" or not isinstance(gcode, str) or not LAYER_MOVE.search(gcode):
        return machine
    return {**machine, "time_lapse_gcode": gcode.rstrip() + "\nG1 Z{layer_z + 0.4} F1200 ; also where the time-lapse is skipped\n"}


def object_settings(model_settings: bytes, cfg: dict, known: set) -> set:
    """Settings given to single objects or parts that OrcaSlicer hasn't got: it drops them without a word."""
    try:
        root = ET.fromstring(model_settings)
    except ET.ParseError:
        raise RuntimeError("Couldn't check the model's per-object settings") from None
    keys = {n.get("key") for n in root.iter() if n.tag.split("}")[-1] == "metadata"}
    # A setting of one object need not be in the project's settings.
    own = {m.get("key") for n in root.iter() if n.tag.split("}")[-1] in ("object", "part") for m in n
           if m.tag.split("}")[-1] == "metadata"}
    return {k for k in keys if k and k not in known and k not in PRESET_META
            and (k in cfg or k in own and not PART_META.fullmatch(k))}


def range_settings(ranges: bytes, known: set) -> set:
    """Settings given to height ranges that OrcaSlicer hasn't got: it drops them without a word."""
    try:
        root = ET.fromstring(ranges)
    except ET.ParseError:
        raise RuntimeError("Couldn't check the model's per-layer settings") from None
    keys = {n.get("opt_key") for n in root.iter()}
    return {k for k in keys if k and k != "extruder" and k not in known}


def unprinted_copies(model: bytes) -> set:
    """(object id, instance number) of the copies the project marks as not to be printed: the instance number is the copy's
    place among its object's build items."""
    seen, found = {}, set()
    try:
        open_elements = []
        for event, element in ET.iterparse(io.BytesIO(model), events=("start", "end")):
            if event == "start":
                open_elements.append(element)
                continue
            open_elements.pop()
            if element.tag.split("}")[-1] == "item":
                ident = element.get("objectid", "")
                number = seen.get(ident, 0)
                seen[ident] = number + 1
                if element.get("printable") == "0":
                    found.add((ident, str(number)))
            if open_elements:
                open_elements[-1].remove(element)  # the meshes are large
    except ET.ParseError:
        return set()  # nothing is known to be left out on purpose
    return found


def plate_objects(model_settings: bytes, plate: int, model: bytes = b"") -> dict:
    """How many object copies each plate of the project lists for printing."""
    try:
        root = ET.fromstring(model_settings)
    except ET.ParseError:
        return {}
    found, unprinted = {}, unprinted_copies(model)
    for p in (n for n in root.iter() if n.tag.split("}")[-1] == "plate"):
        number = next((m.get("value") for m in p if m.get("key") == "plater_id"), "")
        if number and number.isdigit() and (plate == 0 or int(number) == plate):
            instances = [{m.get("key"): m.get("value") for m in n} for n in p if n.tag.split("}")[-1] == "model_instance"]
            found[int(number)] = sum((i.get("object_id"), i.get("instance_id")) not in unprinted for i in instances)
    return found


def prepare(data: bytes, target: str, filament_type: str, filament_color: str, spools: list, bare: bool, spool_preset):
    """Returns (presets, project config, notes, applied filaments, converted from) for a slice with OrcaSlicer. [presets] is
    (machine, process, [filaments]). [spool_preset](machine, type, id) finds the preset for a spool or material."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        cfg = json.loads(z.read("Metadata/project_settings.config"))
        names = z.namelist()
        model_settings = z.read("Metadata/model_settings.config") if "Metadata/model_settings.config" in names else b""
        ranges = z.read("Metadata/layer_config_ranges.xml") if "Metadata/layer_config_ranges.xml" in names else b""
    if not isinstance(cfg, dict):
        raise RuntimeError("Couldn't read the project's settings")
    known = known_settings()
    machines, processes, filaments = preset_index("machine"), preset_index("process"), preset_index("filament")
    source = cfg.get("printer_settings_id", "")
    name = printer_name(cfg, target, machines)
    machine = resolve(machines, name)
    same_printer = not target or target == source
    unused = set()

    process_name, process = process_preset(cfg, machine, processes)
    for key in changed_keys(cfg, 0):
        if usable(key, known) and key in cfg:
            process[key] = translated(key, cfg[key])
        elif key in cfg and "gcode" not in key and key not in BLOCKED:
            unused.add(key)
    kept, swapped = PROCESS_KEYS, []
    wanted_process = cfg.get("print_settings_id", "")
    parent_process = filament_at(cfg, "inherits_group", 0)
    if wanted_process and process_name.split(" @", 1)[0] not in {str(p).split(" @", 1)[0] for p in (wanted_process, parent_process) if p}:
        kept += ("layer_height", "initial_layer_print_height")  # the printer's default must not change these
        swapped.append(f"{NAME} has no \"{short(wanted_process)}\" print settings. It uses \"{short(process_name)}\" "
                     "with the project's layer heights; its walls, infill and speeds may differ.")
    process.update({k: cfg[k] for k in kept if k in known and isinstance(cfg.get(k), str) and cfg[k]})

    count = len(cfg.get("filament_settings_id") or [])
    if spools and len(spools) != count:
        raise RuntimeError(f"The project has {count} filaments, but {len(spools)} were chosen")
    notes, chosen, applied, dropped = swapped, [], [], set()
    parents = cfg.get("inherits_group")
    for i in range(count):
        spool = spools[i] if spools else None
        if spool:
            values = spool_preset(name, spool["type"], spool["id"])
            chosen.append(recoloured(values, spool["color"] or filament_at(cfg, "filament_colour", i)))
            applied.append({**spool, "preset": values["name"]})
            continue
        if spools:
            applied.append(None)
        wanted = filament_at(cfg, "filament_settings_id", i)
        found, values = own_filament(wanted, machine, filaments)
        parent = filament_at({"inherits_group": parents}, "inherits_group", i + 1)
        kind = filament_at(cfg, "filament_type", i)
        other = ""  # the material of a preset that isn't the project's: never its temperatures
        if values and kind and values.get("filament_type", [""])[0].upper() != kind.upper():
            other, found, values = values.get("filament_type", [""])[0], "", {}
        if not values and parent:  # a filament the designer saved under a name of their own: the one it was made from
            found, values = own_filament(parent, machine, filaments)
            if values and (not kind or values.get("filament_type", [""])[0].upper() != kind.upper()):
                found, values = "", {}
        if not values:
            if not kind:
                raise RuntimeError(f"{NAME} has no settings for the filament {wanted}")
            values = spool_preset(name, kind, filament_at(cfg, "filament_ids", i))
            why = f"\"{short(wanted)}\" is for {other}, but the project says {kind}" if other else f"{NAME} has no \"{short(wanted)}\" settings for this printer"
            notes.append(f"{why}. It uses \"{short(values['name'])}\", "
                         "so the designer's temperatures, flow and other settings for that filament aren't used.")
        elif same_printer:
            # The designer's changes belong to their filament preset for their printer.
            for key in changed_keys(cfg, i + 1):
                value = cfg.get(key)
                if usable(key, known) and isinstance(value, list) and len(value) == count:
                    values[key] = translated(key, [value[i]])
                elif key in cfg and "gcode" not in key and key not in BLOCKED:
                    unused.add(key)
        else:
            dropped.update(k for k in changed_keys(cfg, i + 1) if k in cfg and "gcode" not in k and k not in BLOCKED)
        chosen.append(recoloured(values, filament_at(cfg, "filament_colour", i)))
    if not count:  # a plain model
        kind = re.sub(r"[^A-Za-z0-9+\- ]", "", filament_type or "").strip()
        default = machine.get("default_print_profile", "")
        suffix = default.split(" @", 1)[1] if " @" in default else ""
        candidates = [f"Bambu {kind} Basic @{suffix}", f"Bambu {kind} @{suffix}", f"Generic {kind} @{suffix}"] if kind else [f"Bambu PLA Basic @{suffix}"]
        values = next((v for v in (own_filament(c, machine, filaments)[1] for c in candidates) if v), None) or spool_preset(name, kind or "PLA", "")
        chosen.append(recoloured(values, filament_color))
    if same_printer:
        # The printer's settings are OrcaSlicer's own, never the project's: say which of the designer's changes that drops.
        printer = sorted(k for k in changed_keys(cfg, count + 1) if k in cfg and "gcode" not in k and k not in BLOCKED)
        if printer:
            notes.insert(0, f"{NAME} uses its own printer settings, so these of the designer's aren't used: "
                            f"{', '.join(k.replace('_', ' ') for k in printer)}.")

    if dropped:
        notes.insert(0, "The designer changed these filament settings for another printer, so they aren't used: "
                        f"{', '.join(sorted(k.replace('_', ' ') for k in dropped))}.")
    if not bare and not isinstance(cfg.get("different_settings_to_system"), list):
        notes.insert(0, f"The project doesn't say which settings its designer changed, so {NAME}'s own are used.")
    if model_settings:
        unused |= object_settings(model_settings, cfg, known)
    if ranges:
        unused |= range_settings(ranges, known)
    if unused:
        notes.insert(0, f"{NAME} doesn't have these of the designer's settings, so they aren't used: "
                        f"{', '.join(sorted(k.replace('_', ' ') for k in unused))}.")

    by_object = process.get("print_sequence") == "by object" or b'value="by object"' in model_settings
    if by_object and str(machine.get("scan_first_layer")) == "1":
        machine["scan_first_layer"] = "0"  # the X1's scan would run between the objects
    machine = smooth_timelapse_move(machine, process)

    project = {k: cfg[k] for k in PROJECT_KEYS if k in cfg}
    if spools:
        before = cfg.get("filament_colour") or []
        after = [p.get("filament_colour", [""])[0] for p in chosen]
        if [str(c)[:7].upper() for c in before] != [c[:7].upper() for c in after] \
                or any(spool and not same_filament(cfg, i, spool) for i, spool in enumerate(spools)):
            # The designer's purge volumes are for those very filaments and colours: without them OrcaSlicer works them out.
            project["filament_colour"] = after
            if count > 1:  # a single filament has no purge between filaments to work out again
                project.pop("flush_volumes_matrix", None)
                project.pop("flush_volumes_vector", None)

    machine = {**machine, "type": "machine", "name": "pandy printer", "from": "User", "inherits": name,
               "printer_settings_id": "pandy printer"}
    process = {**process, "type": "process", "name": "pandy process", "from": "User", "inherits": process_name,
               "print_settings_id": "pandy process", "compatible_printers": [name]}
    chosen = [{**values, "type": "filament", "name": f"pandy filament {i + 1}", "from": "User", "inherits": values["name"],
               "filament_settings_id": [f"pandy filament {i + 1}"], "compatible_printers": [name]} for i, values in enumerate(chosen)]
    # The app and the result's header take 500 characters of a warning; a longer one can cost all of them.
    return (machine, process, chosen), project, [n[:500] for n in notes], applied, "" if same_printer else source


def same_filament(cfg: dict, i: int, spool: dict) -> bool:
    """Whether the [spool] is surely the project's filament [i], by the same rule as for Bambu Studio."""
    ident, kind = filament_at(cfg, "filament_ids", i), filament_at(cfg, "filament_type", i)
    return spool["id"] != "" and spool["id"] == ident and spool["type"].upper() == kind.upper()


def translated_objects(model_settings: bytes) -> bytes:
    """model_settings.config with the settings of single objects and parts under OrcaSlicer's names."""
    try:
        root = ET.fromstring(model_settings)
    except ET.ParseError:
        return model_settings
    changed = False
    for node in (n for n in root.iter() if n.tag.split("}")[-1] in ("object", "part")):
        for entry in (m for m in node if m.tag.split("}")[-1] == "metadata"):
            value = entry.get("value")
            new = translated(entry.get("key"), value)
            if new != value:
                entry.set("value", new)
                changed = True
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True) if changed else model_settings


def write_job(work: str, data: bytes, presets: tuple, project: dict) -> list:
    """Writes the project and OrcaSlicer's presets into [work]; returns the arguments that load them."""
    machine, process, filaments = presets
    source = zipfile.ZipFile(io.BytesIO(data))
    with zipfile.ZipFile(os.path.join(work, "model.3mf"), "w", zipfile.ZIP_DEFLATED) as out:
        for info in source.infolist():
            if info.filename == "Metadata/project_settings.config":
                body = json.dumps(project).encode()
            elif info.filename == "Metadata/model_settings.config":
                body = translated_objects(source.read(info.filename))
            else:
                body = source.read(info.filename)
            out.writestr(info, body)
    # OrcaSlicer finds the presets a command line names only in its registry of user presets, next to its system ones.
    registry = os.path.join(work, "data")
    os.makedirs(os.path.join(registry, "system"))
    shutil.copy(os.path.join(home(), "resources", "profiles", "BBL.opc"), os.path.join(registry, "system"))
    files = []
    for kind, preset in [("machine", machine), ("process", process), *(("filament", f) for f in filaments)]:
        folder = os.path.join(registry, "user", "default", kind)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{preset['name']}.json")
        with open(path, "w") as f:
            json.dump({**preset, "version": version()}, f)
        files.append(path)
    return ["--load-settings", f"{files[0]};{files[1]}", "--load-filaments", ";".join(files[2:]), "--datadir", registry]


def fill_printer_id(sliced: bytes, model: str) -> bytes:
    """OrcaSlicer leaves the printer's model id out of slice_info.config; the printer and Pandy read it there."""
    found = resolve(preset_index("machine"), model).get("model_id", "")
    if not re.fullmatch(r"[A-Za-z0-9\-]+", found):
        return sliced
    source = zipfile.ZipFile(io.BytesIO(sliced))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for info in source.infolist():
            body = source.read(info.filename)
            if info.filename == "Metadata/slice_info.config":
                body = body.replace(b'key="printer_model_id" value=""', f'key="printer_model_id" value="{found}"'.encode())
            out.writestr(info, body)
    return buf.getvalue()


def check_nothing_left_out(sliced: bytes, listed: dict):
    """OrcaSlicer leaves objects that are off the plate out of the print without failing."""
    z = zipfile.ZipFile(io.BytesIO(sliced))
    for number, count in listed.items():
        try:
            printed = len([o for o in json.loads(z.read(f"Metadata/plate_{number}.json"))["bbox_objects"] if o.get("name") != "wipe_tower"])
        except KeyError:
            continue  # a plate that wasn't asked for, or has nothing on it
        # The pictures' boxes hold one entry for copies that are alike; the G-code's header names every copy it prints.
        if f"Metadata/plate_{number}.gcode" in z.namelist():
            with z.open(f"Metadata/plate_{number}.gcode") as gcode:
                labels = re.search(rb"(?m)^; model label id: ([0-9,]+)", gcode.read(65536))
            if labels:
                printed = len(labels[1].split(b","))
        if printed < count:
            raise RuntimeError(f"{NAME} would leave {count - printed} of the {count} objects on plate {number} out: they don't "
                               "fit on this printer's plate. Use Bambu Studio for this print.")


def slice_project(work: str, data: bytes, plate: int, target: str, filament_type: str, filament_color: str, spools: list, bare: bool,
                  overrides: list, timeout: int, spool_preset):
    """Slices [data] in [work] with OrcaSlicer. Returns (sliced file, result.json, warnings, applied filaments, converted from)."""
    presets, project, notes, applied, converted_from = prepare(data, target, filament_type, filament_color, spools, bare, spool_preset)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        listed = plate_objects(z.read("Metadata/model_settings.config"), plate,
                               z.read("3D/3dmodel.model") if "3D/3dmodel.model" in z.namelist() else b"") \
            if not bare and "Metadata/model_settings.config" in z.namelist() else {}
    out_dir = os.path.join(work, "out")
    load = write_job(work, data, presets, project)
    # --allow-newer-file: projects from a newer Bambu Studio are refused otherwise; their settings aren't used as they are.
    # --arrange 0: OrcaSlicer would move a placed plate's objects, and with that miss that they stand too close.
    # A plain model's build plate: OrcaSlicer takes it from the file's plate or the command line, not the settings.
    chosen_plate = [f"--curr-bed-type={project['curr_bed_type']}"] if bare and project.get("curr_bed_type") else []
    cmd = [ORCA, *load, "--allow-newer-file", "--arrange", "1" if bare else "0", *chosen_plate, *overrides, "--slice", str(plate),
           "--export-3mf", "sliced.gcode.3mf", "--outputdir", out_dir, "--uptodate", os.path.join(work, "model.3mf")]
    env = {**os.environ, "HOME": work, "LC_ALL": "C"}
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=work, env=env)
    result = {}
    path = os.path.join(out_dir, "result.json")
    if os.path.exists(path):
        with open(path) as f:
            result = json.load(f)
    out = os.path.join(out_dir, "sliced.gcode.3mf")
    if not os.path.exists(out) or result.get("return_code", p.returncode) not in (0, None):
        msg = result.get("error_string") or (p.stderr or p.stdout or "").strip().splitlines()[-5:]
        raise RuntimeError(f"{NAME} couldn't slice it: {msg}")
    found = result.get("warnings")
    if not isinstance(found, list):
        raise RuntimeError(f"{NAME} didn't say whether it used the settings as asked")
    replaced = sorted({str(w.get("key") or w.get("class")) for w in found if w.get("class") != SLICING_WARNING})
    if replaced:
        raise RuntimeError(f"{NAME} replaced settings it doesn't understand ({', '.join(replaced)}). Use Bambu Studio for this print.")
    notes += [str(w["text"]).strip()[:500] for w in found if w.get("text")]
    notes += [str(p_["warning_message"]).strip()[:500] for p_ in result.get("sliced_plates") or [] if p_.get("warning_message")]
    with open(out, "rb") as f:
        sliced = f.read()
    check_nothing_left_out(sliced, listed)
    sliced = fill_printer_id(sliced, presets[0].get("printer_model", ""))
    return sliced, result, list(dict.fromkeys(notes))[:20], applied, converted_from
