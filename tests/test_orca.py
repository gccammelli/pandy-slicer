"""OrcaSlicer's job preparation and checks, with a stand-in for its presets and command line."""
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from xml.etree import ElementTree as ET
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pandy_slicer"))
import orca  # noqa: E402
import server  # noqa: E402

A1, P1S = "Bambu Lab A1 0.4 nozzle", "Bambu Lab P1S 0.4 nozzle"
PLA, PETG = "Bambu PLA Basic @BBL A1", "Generic PETG @BBL A1"


def project(cfg: dict, model_settings: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        if model_settings:
            z.writestr("Metadata/model_settings.config", model_settings)
    return buf.getvalue()


def plate(objects: int) -> str:
    instances = "<model_instance/>" * objects
    return f'<config><plate><metadata key="plater_id" value="1"/>{instances}</plate></config>'


class OrcaCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = folder.name
        for name, value in (("AppRun", ""), ("pandy/version", "2.5.5"), ("resources/profiles/BBL.opc", ""),
                            ("pandy/settings.txt", "wall_loops sparse_infill_pattern ensure_vertical_shell_thickness print_sequence "
                                                   "timelapse_type curr_bed_type enable_prime_tower nozzle_temperature layer_height "
                                                   "machine_start_gcode name")):
            self.write(name, value)
        common = {"instantiation": "true", "compatible_printers": [A1]}
        machine = {"printer_model": "Bambu Lab A1", "default_print_profile": "0.20mm Standard @BBL A1",
                   "time_lapse_gcode": "G1 Z{layer_z} F1200", "scan_first_layer": "1"}
        self.preset("machine", "Bambu Lab A1", {"model_id": "N2S"})
        self.preset("machine", A1, {**machine, "machine_start_gcode": "G28"})
        self.preset("machine", P1S, {**machine, "printer_model": "Bambu Lab P1S", "default_print_profile": "0.20mm Standard @BBL X1C"})
        self.preset("process", "0.20mm Standard @BBL A1", {"wall_loops": "2"})
        self.preset("process", "0.20mm Standard @BBL X1C", {"wall_loops": "2"})
        self.preset("filament", PLA, {**common, "filament_type": ["PLA"], "nozzle_temperature": ["220"], "filament_id": "GFA00"})
        self.preset("filament", PETG, {**common, "filament_type": ["PETG"], "filament_id": "GFG99"})
        self.preset("filament", "Bambu PLA Basic @BBL P1S", {**common, "compatible_printers": [P1S], "filament_type": ["PLA"]})
        patcher = patch.object(orca, "ORCA", os.path.join(self.home, "AppRun"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        path = os.path.join(self.home, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def preset(self, kind, name, values):
        self.write(f"pandy/BBL/{kind}/{name}.json", json.dumps({"name": name, **values}))

    def cfg(self, **more):
        return {"printer_settings_id": A1, "print_settings_id": "0.20mm Standard @BBL A1", "filament_settings_id": [PLA],
                "filament_colour": ["#FF0000"], "filament_type": ["PLA"], "different_settings_to_system": ["", "", ""], **more}

    def spool(self, machine, kind, filament_id=""):
        folder = os.path.join(orca.presets_dir(), "filament")
        return server.spool_preset(machine, kind, filament_id, folder=folder, slicer=orca.NAME)

    def prepare(self, cfg, target="", spools=(), model_settings=""):
        return orca.prepare(project(cfg, model_settings), target, "", "", list(spools), False, self.spool)


class Prepare(OrcaCase):
    def test_nothing_of_the_project_but_placement_reaches_the_slicer(self):
        cfg = self.cfg(printable_area=["0x0"], machine_start_gcode="M104 S999", filament_start_gcode=["x"],
                       post_process=["sh"], wall_loops="9", different_settings_to_system=["machine_start_gcode;post_process", "", ""])
        (machine, process, filaments), kept, notes, _, converted = self.prepare(cfg)
        self.assertEqual("G28", machine["machine_start_gcode"])
        self.assertNotIn("post_process", process)
        self.assertEqual("2", process["wall_loops"])  # not listed as changed
        self.assertEqual(["0x0"], kept["printable_area"])
        self.assertTrue(set(kept) <= set(orca.PROJECT_KEYS))
        self.assertEqual(("", []), (converted, notes))

    def test_designers_changes_apply_in_orcaslicers_words_and_the_others_are_named(self):
        cfg = self.cfg(wall_loops="4", sparse_infill_pattern="zig-zag", ensure_vertical_shell_thickness="enabled",
                       circle_compensation_speed=["200"], nozzle_temperature=["230"],
                       different_settings_to_system=["wall_loops;sparse_infill_pattern;ensure_vertical_shell_thickness;circle_compensation_speed",
                                                     "nozzle_temperature", ""])
        (_, process, filaments), _, notes, _, _ = self.prepare(cfg)
        self.assertEqual(("4", "rectilinear", "ensure_all"),
                         (process["wall_loops"], process["sparse_infill_pattern"], process["ensure_vertical_shell_thickness"]))
        self.assertEqual(["230"], filaments[0]["nozzle_temperature"])
        self.assertEqual(1, len(notes))
        self.assertIn("circle compensation speed", notes[0])

    def test_per_object_settings_orcaslicer_lacks_are_named(self):
        settings = '<config><object id="1"><metadata key="name" value="a"/><metadata key="only_bambu" value="1"/></object></config>'
        notes = self.prepare(self.cfg(only_bambu="0", name="p"), model_settings=settings)[2]
        self.assertIn("only bambu", notes[0])
        self.assertNotIn("name", notes[0])
        with self.assertRaisesRegex(RuntimeError, "per-object"):
            self.prepare(self.cfg(), model_settings="<config>")

    def test_a_setting_only_one_object_has_is_named_and_what_isnt_a_setting_is_not(self):
        settings = ('<config><object id="1"><metadata key="name" value="a"/><metadata key="extruder" value="1"/>'
                    '<metadata face_count="12"/><part id="2"><metadata key="matrix" value="1"/>'
                    '<metadata key="source_file" value="a.stl"/><metadata key="circle_compensation_speed" value="9"/>'
                    '</part></object><plate><metadata key="plater_id" value="1"/></plate></config>')
        notes = self.prepare(self.cfg(), model_settings=settings)[2]
        self.assertEqual(1, len(notes))
        self.assertIn("aren't used: circle compensation speed.", notes[0])

    def test_height_range_settings_orcaslicer_lacks_are_named(self):
        def prepare(ranges):
            buf = io.BytesIO(project(self.cfg()))
            with zipfile.ZipFile(buf, "a") as z:
                z.writestr("Metadata/layer_config_ranges.xml", ranges)
            return orca.prepare(buf.getvalue(), "", "", "", [], False, self.spool)[2]

        notes = prepare('<objects><object id="1"><range min_z="0" max_z="1"><option opt_key="extruder">0</option>'
                        '<option opt_key="layer_height">0.2</option><option opt_key="circle_compensation_speed">9</option>'
                        '</range></object></objects>')
        self.assertEqual(1, len(notes))
        self.assertIn("aren't used: circle compensation speed.", notes[0])
        with self.assertRaisesRegex(RuntimeError, "per-layer"):
            prepare("<objects>")

    def test_conversion_takes_the_target_printers_own_presets(self):
        cfg = self.cfg(nozzle_temperature=["230"], different_settings_to_system=["", "nozzle_temperature", "retraction_length"])
        (machine, process, filaments), _, notes, _, converted = self.prepare(cfg, P1S)
        self.assertEqual((P1S, "0.20mm Standard @BBL X1C", "Bambu PLA Basic @BBL P1S"),
                         (machine["inherits"], process["inherits"], filaments[0]["inherits"]))
        self.assertNotIn("nozzle_temperature", filaments[0])  # the designer's was for another printer
        self.assertEqual(A1, converted)
        self.assertEqual(1, len(notes))
        self.assertIn("for another printer, so they aren't used: nozzle temperature", notes[0])

    def test_missing_printer_or_filament_is_said_and_never_swapped_for_another_material(self):
        for printer in ("Bambu Lab H3C", "Bambu Lab P3C"):
            with self.subTest(printer), self.assertRaisesRegex(RuntimeError, f"OrcaSlicer has no settings for the {printer}"):
                self.prepare(self.cfg(), f"{printer} 0.4 nozzle")
        notes = self.prepare(self.cfg(filament_settings_id=["My PETG"], filament_type=["PETG"]))[2]
        self.assertIn('It uses "Generic PETG"', notes[0])
        with self.assertRaisesRegex(RuntimeError, "OrcaSlicer has no ABS settings"):
            self.prepare(self.cfg(filament_settings_id=["My ABS"], filament_type=["ABS"]))
        with self.assertRaisesRegex(RuntimeError, "filament My ABS"):
            self.prepare(self.cfg(filament_settings_id=["My ABS"], filament_type=[]))

    def test_a_designers_own_printer_uses_that_of_its_model(self):
        cfg = self.cfg(printer_settings_id="My A1", printer_model="Bambu Lab A1", printer_variant="0.4",
                       print_settings_id="Mine", inherits_group=["0.20mm Standard @BBL A1"])
        machine, process, _ = self.prepare(cfg)[0]
        self.assertEqual((A1, "0.20mm Standard @BBL A1"), (machine["inherits"], process["inherits"]))

    def test_spools_replace_filaments_and_new_colours_drop_the_old_purge_volumes(self):
        cfg = self.cfg(filament_settings_id=[PLA, PLA], filament_colour=["#FF0000", "#0000FF"],
                       flush_volumes_matrix=["0", "1", "1", "0"], different_settings_to_system=["", "", "", ""])
        petg = {"type": "PETG", "id": "GFG99", "color": "#00FF00"}
        (_, _, filaments), kept, _, applied, _ = self.prepare(cfg, spools=[None, petg])
        self.assertEqual([None, {**petg, "preset": PETG}], applied)
        self.assertEqual(["#FF0000", "#00FF00"], kept["filament_colour"])
        self.assertNotIn("flush_volumes_matrix", kept)
        self.assertEqual(["pandy filament 2"], filaments[1]["filament_settings_id"])
        same = {**cfg, "filament_type": ["PLA", "PETG"], "filament_ids": ["GFA00", "GFG99"]}
        self.assertIn("flush_volumes_matrix", self.prepare(same, spools=[None, {**petg, "color": ""}])[1])
        self.assertNotIn("flush_volumes_matrix", self.prepare(cfg, spools=[None, {**petg, "color": ""}])[1])
        with self.assertRaisesRegex(RuntimeError, "2 filaments, but 1"):
            self.prepare(cfg, spools=[petg])

    def test_fixes_for_by_object_and_smooth_timelapse(self):
        cfg = self.cfg(print_sequence="by object", timelapse_type="1")
        machine = self.prepare(cfg)[0][0]
        self.assertEqual("0", machine["scan_first_layer"])
        self.assertIn("also where the time-lapse is skipped", machine["time_lapse_gcode"])
        machine = self.prepare(self.cfg(), model_settings='<config value="by object"/>')[0][0]
        self.assertEqual("0", machine["scan_first_layer"])
        machine = self.prepare(self.cfg())[0][0]
        self.assertEqual(("1", "G1 Z{layer_z} F1200"), (machine["scan_first_layer"], machine["time_lapse_gcode"]))


class Slice(OrcaCase):
    def run_orca(self, objects=1, printed=1, warnings=(), code=0, data=None, plate_warning="floating"):
        def fake(cmd, cwd, **kwargs):
            self.cmd = cmd
            out = cmd[cmd.index("--outputdir") + 1]
            os.makedirs(out)
            with open(os.path.join(out, "result.json"), "w") as f:
                json.dump({"return_code": code, "warnings": None if warnings is None else list(warnings), "error_string": "Bad" if code else "Success.",
                           "sliced_plates": [{"warning_message": plate_warning}]}, f)
            if not code:
                with zipfile.ZipFile(os.path.join(out, "sliced.gcode.3mf"), "w") as z:
                    z.writestr("Metadata/plate_1.json", json.dumps({"bbox_objects": [{"name": "a"}] * printed + [{"name": "wipe_tower"}]}))
                    z.writestr("Metadata/slice_info.config", '<metadata key="printer_model_id" value=""/>')
            return types.SimpleNamespace(returncode=code, stdout="", stderr="")
        work = os.path.join(self.home, f"work{len(os.listdir(self.home))}")
        os.makedirs(work)
        with patch.object(orca.subprocess, "run", side_effect=fake):
            return orca.slice_project(work, data or project(self.cfg(), plate(objects)), 1, "", "", "", [], False,
                                      ["--wall-loops=3"], 5, self.spool)

    def test_command_loads_only_pandys_presets_and_keeps_the_placement(self):
        sliced, _, warnings, _, _ = self.run_orca()
        self.assertEqual("0", self.cmd[self.cmd.index("--arrange") + 1])
        self.assertIn("--allow-newer-file", self.cmd)
        self.assertIn("--wall-loops=3", self.cmd)
        self.assertEqual(["floating"], warnings)
        self.assertIn(b'value="N2S"', zipfile.ZipFile(io.BytesIO(sliced)).read("Metadata/slice_info.config"))

    def test_warnings_pass_but_replaced_settings_refuse(self):
        slicing = {"class": orca.SLICING_WARNING, "text": "thin"}
        self.assertEqual(["thin", "floating"], self.run_orca(warnings=[slicing])[2])
        with self.assertRaisesRegex(RuntimeError, "replaced settings.*seam_gap"):
            self.run_orca(warnings=[{"class": "config_value_substituted", "key": "seam_gap"}])

    def test_objects_left_off_the_plate_and_failures_refuse(self):
        with self.assertRaisesRegex(RuntimeError, "leave 1 of the 2 objects"):
            self.run_orca(objects=2, printed=1)
        with self.assertRaisesRegex(RuntimeError, "OrcaSlicer couldn't slice it: Bad"):
            self.run_orca(code=-50)

    def test_the_server_slices_with_orca_only_when_asked_and_checks_the_result(self):
        with patch.object(orca, "slice_project", return_value=(project({}), {}, ["w"], [], "")) as used, \
                patch.object(server, "check_safe") as safe, patch.object(server, "PROFILES", self.home), \
                patch.object(server, "BBL", self.home):
            _, info = server.slice_3mf(project(self.cfg()), 1, engine="orca")
        self.assertEqual(("orca", ["w"]), (info["engine"], info["warnings"]))
        used.assert_called_once()
        safe.assert_called_once()

    def test_engines_lists_orca_only_when_installed(self):
        with patch.object(server, "VERSION", "1", create=True):
            self.assertEqual(["bambu", "orca"], [e["id"] for e in server.engines()])
            with patch.object(orca, "ORCA", "/nowhere/AppRun"):
                self.assertEqual(["bambu"], [e["id"] for e in server.engines()])


class Corners(OrcaCase):
    def test_presets_inherit_and_include_and_values_are_translated(self):
        self.preset("process", "base", {"a": "1", "b": "1"})
        self.preset("process", "extra", {"b": "2"})
        self.preset("process", "child", {"inherits": "base", "include": ["extra"], "c": "3"})
        found = orca.resolve(orca.preset_index("process"), "child")
        self.assertEqual(("1", "2", "3"), (found["a"], found["b"], found["c"]))
        self.assertEqual("rectilinear", orca.translated("sparse_infill_pattern", "zig-zag"))
        self.assertEqual(7, orca.translated("sparse_infill_pattern", 7))

    def test_process_settings_come_from_the_same_name_on_the_target_or_not_at_all(self):
        self.preset("process", "0.16mm Fine @BBL X1C", {})
        processes = orca.preset_index("process")
        machine = {"name": P1S, "default_print_profile": "0.20mm Standard @BBL X1C"}
        self.assertEqual("0.16mm Fine @BBL X1C", orca.process_preset({"print_settings_id": "0.16mm Fine @BBL A1"}, machine, processes)[0])
        with self.assertRaisesRegex(RuntimeError, "no print settings"):
            orca.process_preset({}, {"name": P1S}, processes)

    def test_plate_lists_and_project_settings_that_cant_be_read(self):
        self.assertEqual({}, orca.plate_objects(b"<config>", 1))
        self.assertEqual({}, orca.plate_objects(plate(2).encode(), 2))
        with self.assertRaisesRegex(RuntimeError, "Couldn't read"):
            orca.prepare(project([]), "", "", "", [], False, self.spool)

    def test_a_changed_filament_setting_orcaslicer_lacks_is_named(self):
        notes = self.prepare(self.cfg(only_bambu=["1"], different_settings_to_system=["", "only_bambu", ""]))[2]
        self.assertIn("only bambu", notes[0])

    def test_a_plain_model_takes_the_material_asked_for_or_pla(self):
        cfg = {"printer_settings_id": A1}
        for kind, expected in (("", PLA), ("PETG", PETG), ("PLA", PLA)):
            (_, _, filaments), _, _, _, _ = orca.prepare(project(cfg), "", kind, "#112233", [], True, self.spool)
            self.assertEqual((expected, ["#112233"]), (filaments[0]["inherits"], filaments[0]["filament_colour"]))

    def test_printer_id_and_left_out_check_leave_what_they_cant_tell_alone(self):
        sliced = project({})
        self.assertEqual(sliced, orca.fill_printer_id(sliced, "Bambu Lab P1S"))
        orca.check_nothing_left_out(sliced, {1: 2})


class Disclosed(OrcaCase):
    def test_every_changed_printer_setting_is_named_and_none_is_applied(self):
        cfg = self.cfg(wall_loops=["9"], layer_height="0.3", machine_start_gcode="x",
                       different_settings_to_system=["", "", "layer_height;machine_start_gcode"])
        (machine, _, _), _, notes, _, _ = self.prepare(cfg)
        self.assertIn("its own printer settings", notes[0])
        self.assertIn("layer height", notes[0])
        self.assertNotIn("gcode", notes[0])
        self.assertNotIn("layer_height", machine)

    def test_a_stand_in_filament_says_the_designers_values_are_gone(self):
        notes = self.prepare(self.cfg(filament_settings_id=["My PETG"], filament_type=["PETG"]))[2]
        self.assertIn("temperatures, flow and other settings", notes[0])

    def test_a_renamed_filament_is_sliced_as_the_one_it_was_made_from_with_the_designers_changes(self):
        cfg = self.cfg(filament_settings_id=["case filament"], filament_type=["PETG"], inherits_group=["", PETG, ""],
                       nozzle_temperature=["230"], different_settings_to_system=["", "nozzle_temperature", ""])
        (_, _, filaments), _, notes, _, _ = self.prepare(cfg)
        self.assertEqual((PETG, ["230"], []), (filaments[0]["inherits"], filaments[0]["nozzle_temperature"], notes))

    def test_a_renamed_filament_made_from_another_material_takes_the_projects_material(self):
        for kind in (["PETG"], []):
            cfg = self.cfg(filament_settings_id=["My filament"], filament_type=kind, inherits_group=["", PLA, ""])
            if not kind:
                with self.assertRaisesRegex(RuntimeError, "filament My filament"):
                    self.prepare(cfg)
                continue
            (_, _, filaments), _, notes, _, _ = self.prepare(cfg)
            self.assertEqual(PETG, filaments[0]["inherits"])
            self.assertIn('It uses "Generic PETG"', notes[0])

    def test_a_preset_of_another_material_is_not_used_under_its_own_name_either(self):
        (_, _, filaments), _, notes, _, _ = self.prepare(self.cfg(filament_type=["PETG"]))
        self.assertEqual(PETG, filaments[0]["inherits"])
        self.assertIn('"Bambu PLA Basic" is for PLA, but the project says PETG. It uses "Generic PETG"', notes[0])

    def test_long_names_and_lists_keep_each_warning_short_and_readable(self):
        keys = [f"only_bambu_{i}" for i in range(80)]
        cfg = self.cfg(print_settings_id="p" * 9000, filament_settings_id=["f" * 9000], filament_type=["PETG"],
                       different_settings_to_system=[";".join(keys), "", ""], **{k: "1" for k in keys})
        notes = self.prepare(cfg)[2]
        self.assertTrue(all(len(n) <= 500 for n in notes))
        self.assertTrue(any("print settings. It uses" in n for n in notes))
        self.assertTrue(any('It uses "Generic PETG"' in n for n in notes))

    def test_a_print_preset_orcaslicer_lacks_is_named_and_the_layer_height_stays(self):
        cfg = self.cfg(print_settings_id="0.12mm Mine @BBL A1", layer_height="0.12", wall_loops="6")
        (_, process, _), _, notes, _, _ = self.prepare(cfg)
        self.assertEqual(("0.12", "2"), (process["layer_height"], process["wall_loops"]))
        self.assertIn('no "0.12mm Mine" print settings. It uses "0.20mm Standard"', notes[0])

    def test_a_project_that_doesnt_list_its_changes_is_said_to_and_an_empty_list_isnt(self):
        cfg = self.cfg()
        del cfg["different_settings_to_system"]
        self.assertIn("doesn't say which settings", self.prepare(cfg)[2][0])
        self.assertEqual([], self.prepare(self.cfg())[2])

    def test_a_plain_models_filament_is_one_made_for_the_printer(self):
        self.preset("filament", "Bambu PLA Basic @BBL X1C", {"instantiation": "true", "compatible_printers": [A1], "filament_type": ["PLA"]})
        filaments = self.prepare(self.cfg(filament_settings_id=[]), P1S)[0][2]
        self.assertEqual("Bambu PLA Basic @BBL P1S", filaments[0]["inherits"])

    def test_the_only_filament_takes_the_chosen_spools_colour(self):
        cfg = self.cfg(filament_colour=["#BECF00"], flush_volumes_matrix=["0"])
        petg = {"type": "PETG", "id": "GFG99", "color": "#FF0000"}
        kept = self.prepare(cfg, spools=[petg])[1]
        self.assertEqual(["#FF0000"], kept["filament_colour"])
        self.assertIn("flush_volumes_matrix", kept)

    def test_a_colour_with_alpha_is_kept_beside_a_replaced_spool(self):
        cfg = self.cfg(filament_settings_id=[PLA, PLA], filament_type=["PLA", "PLA"], filament_colour=["#FF0000FF", "#0000FFFF"])
        kept = self.prepare(cfg, spools=[{"type": "PLA", "id": "GFA00", "color": "#00FF00"}, None])[1]
        self.assertEqual(["#00FF00", "#0000FFFF"], kept["filament_colour"])

    def test_an_objects_settings_are_written_in_orcaslicers_words(self):
        settings = ('<config><object id="1"><metadata key="support_style" value="tree_organic"/><part id="2">'
                    '<metadata key="sparse_infill_pattern" value="zig-zag"/></part></object></config>')
        presets, kept = self.prepare(self.cfg(), model_settings=settings)[:2]
        orca.write_job(self.home, project(self.cfg(), settings), presets, kept)
        with zipfile.ZipFile(os.path.join(self.home, "model.3mf")) as z:
            written = z.read("Metadata/model_settings.config").decode()
        self.assertIn('value="organic"', written)
        self.assertIn('value="rectilinear"', written)

    def test_an_unknown_slicer_is_refused_by_the_slicing_itself(self):
        with self.assertRaisesRegex(RuntimeError, "doesn't have that slicer"):
            server.slice_3mf(project(self.cfg()), 1, engine="prusa")


class Copies(OrcaCase):
    def sliced(self, labels: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("Metadata/plate_1.json", json.dumps({"bbox_objects": [{"name": "a"}]}))  # one box for copies alike
            z.writestr("Metadata/plate_1.gcode", f"; HEADER_BLOCK_START\n; model label id: {labels}\nG28\n")
        return buf.getvalue()

    def test_copies_that_are_alike_are_counted_one_by_one(self):
        orca.check_nothing_left_out(self.sliced("8,9"), {1: 2})
        with self.assertRaisesRegex(RuntimeError, "leave 1 of the 2 objects"):
            orca.check_nothing_left_out(self.sliced("8"), {1: 2})

    def test_a_copy_marked_not_to_be_printed_is_not_missed(self):
        model = (b'<build><item objectid="19" printable="1"/><item objectid="29" printable="1"/>'
                 b'<item objectid="19" printable="0"/></build>')
        instance = '<model_instance><metadata key="object_id" value="{}"/><metadata key="instance_id" value="{}"/></model_instance>'
        settings = ('<config><plate><metadata key="plater_id" value="1"/>'
                    + "".join(instance.format(*i) for i in ((19, 0), (19, 1), (29, 0))) + "</plate></config>").encode()
        self.assertEqual({1: 2}, orca.plate_objects(settings, 1, model))
        self.assertEqual({1: 3}, orca.plate_objects(settings, 1))


    def test_build_items_are_read_as_xml(self):
        model = (b"<model xmlns='http://schemas.microsoft.com/3dmanufacturing/core/2015/02'><!-- <item objectid='19'/> -->"
                 b"<build><item objectid='19'/><item objectid='19' printable='0'/></build></model>")
        self.assertEqual({("19", "1")}, orca.unprinted_copies(model))
        self.assertEqual(set(), orca.unprinted_copies(b"<model>"))


class PlainModelPlate(OrcaCase):
    """The build plate of a plain model decides the bed temperature, so both slicers have to be told it."""
    CODES = server.BED_TYPE_LABELS
    MODEL = {"3D/3dmodel.model": "<model/>"}

    def model(self, plate_type=None):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            for name, text in self.MODEL.items():
                z.writestr(name, text)
            if plate_type:
                z.writestr("Metadata/model_settings.config", '<config><plate><metadata key="plater_id" value="1"/>'
                           f'<metadata key="bed_type" value="{plate_type}"/></plate></config>')
        return buffer.getvalue()

    def told(self, engine, bed_type="auto", plate_type=None):
        """The plate in the settings the slicer is given."""
        seen = []

        def bambu(data, *args):
            seen.append(data)
            raise RuntimeError("stop")

        def orcaslicer(work, data, *args):
            seen.append(data)
            raise RuntimeError("stop")

        profiles = os.path.join(self.home, "bambu")
        os.makedirs(os.path.join(profiles, "machine"), exist_ok=True)
        with open(os.path.join(profiles, "machine", "Bambu Lab A1.json"), "w") as f:
            json.dump({"default_bed_type": "Textured PEI Plate"}, f)
        with patch.object(server, "BBL", profiles), patch.object(server, "conversion", side_effect=bambu), \
                patch.object(server.orca, "slice_project", side_effect=orcaslicer), patch.object(server.orca, "presets_dir", return_value=""), \
                self.assertRaisesRegex(RuntimeError, "stop"):
            server.slice_3mf(self.model(plate_type), 1, target=A1, bed_type=bed_type, engine=engine)
        return json.loads(zipfile.ZipFile(io.BytesIO(seen[0])).read("Metadata/project_settings.config")).get("curr_bed_type")

    def test_every_chosen_plate_and_the_usual_one_without_a_choice(self):
        for engine in ("bambu", "orca"):
            for code, label in self.CODES.items():
                self.assertEqual(label, self.told(engine, code), (engine, code))
            self.assertEqual("Textured PEI Plate", self.told(engine), engine)
            self.assertIsNone(self.told(engine, plate_type="Cool Plate"), engine)  # the file's own plate stands

    def test_the_printer_name_cannot_reach_other_files(self):
        profiles = os.path.join(self.home, "bambu")
        for name, body in (("machine/A.json", "[1]"), ("elsewhere.json", '{"default_bed_type": "Textured PEI Plate"}'),
                           ("machine/C.json", "{"), ("machine/D.json", '{"default_bed_type": "Nothing Plate"}')):
            self.write(os.path.join("bambu", name), body)
        with patch.object(server, "BBL", profiles):
            for printer in ("../elsewhere", "A", "C", "D"):
                self.assertEqual((self.model(), ""), server.usual_plate(self.model(), f"{printer} 0.4 nozzle"), printer)

    def test_only_plates_that_name_none_get_the_usual_one(self):
        self.write("bambu/machine/B.json", '{"default_bed_type": "Textured PEI Plate"}')
        named = '<metadata key = "bed_type" value="Cool Plate"/>'
        mixed = f'<config><plate><metadata key="plater_id" value="1"/></plate><plate>{named}</plate></config>'
        with patch.object(server, "BBL", os.path.join(self.home, "bambu")):
            for name, body in (("Metadata/model_settings.config", mixed.encode()),
                               ("metadata/Model_Settings.config", mixed.encode("utf-16"))):
                data = io.BytesIO()
                with zipfile.ZipFile(data, "w") as z:
                    z.writestr(name, body)
                out, code = server.usual_plate(data.getvalue(), "B 0.4 nozzle")
                plates = ET.fromstring(zipfile.ZipFile(io.BytesIO(out)).read(name)).findall("plate")
                self.assertEqual("", code)
                self.assertEqual([["Textured PEI Plate"], ["Cool Plate"]],
                                 [[m.get("value") for m in p.findall("metadata") if m.get("key") == "bed_type"] for p in plates])
            for body, expected in (("<config/>", "textured_plate"), ("<config>", "")):
                data = io.BytesIO()
                with zipfile.ZipFile(data, "w") as z:
                    z.writestr("Metadata/model_settings.config", body)
                self.assertEqual((data.getvalue(), expected), server.usual_plate(data.getvalue(), "B 0.4 nozzle"), body)

    def test_orcaslicer_takes_the_plate_on_its_command_line(self):
        def fake(cmd, **kwargs):
            self.cmd = cmd
            raise RuntimeError("stop")

        for label in self.CODES.values():
            work = os.path.join(self.home, f"work{len(os.listdir(self.home))}")
            os.makedirs(work)
            data = project({"curr_bed_type": label, "printer_settings_id": "", "print_settings_id": "", "filament_settings_id": []})
            with patch.object(orca.subprocess, "run", side_effect=fake), self.assertRaisesRegex(RuntimeError, "stop"):
                orca.slice_project(work, data, 1, A1, "PLA", "", [], True, [], 5, self.spool)
            self.assertIn(f"--curr-bed-type={label}", self.cmd)


class Refusals(OrcaCase):
    run_orca = Slice.run_orca

    def test_a_long_plate_warning_is_cut_like_the_others(self):
        self.assertEqual(["x" * 500], self.run_orca(plate_warning="x" * 9000)[2])

    def test_a_result_that_doesnt_say_what_it_replaced_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "didn't say"):
            self.run_orca(warnings=None)


class Http(unittest.TestCase):
    def setUp(self):
        self.http = server.Server(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        patcher = patch.multiple(server, TOKEN="test", VERSION="1.2.3", create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection(*self.http.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body=body, headers={"Authorization": "Bearer test"})
        response = conn.getresponse()
        return response.status, json.loads(response.read() or "{}") if response.getheader("Content-Type", "").startswith("application/json") else {}

    def test_health_lists_both_and_a_missing_slicer_is_refused_without_slicing(self):
        with patch.object(orca, "version", return_value="2.5.5"), patch.object(server, "slice_3mf", return_value=(b"x", {})) as slicing:
            health = self.request("GET", "/health")[1]
            self.assertEqual(["bambu", "orca"], [e["id"] for e in health["engines"]])
            self.assertIs(True, health["plain_plates"])
            self.assertEqual(400, self.request("POST", "/slice?engine=prusa", b"PKx")[0])
            slicing.assert_not_called()
            self.assertEqual(200, self.request("POST", "/slice?engine=orca", b"PKx")[0])
            self.assertEqual("orca", slicing.call_args.kwargs["engine"])
        with patch.object(orca, "version", return_value=""), patch.object(server, "slice_3mf") as slicing:
            self.assertEqual(400, self.request("POST", "/slice?engine=orca", b"PKx")[0])
            slicing.assert_not_called()


class BambuStaysTheSame(unittest.TestCase):
    def test_chosen_spools_still_reach_bambu_studio_and_are_reported(self):
        cfg = {"printer_settings_id": A1, "filament_settings_id": [PLA]}
        applied = [{"type": "PETG", "id": "", "color": "", "preset": PETG}]

        def fake(cmd, **kwargs):
            out = cmd[cmd.index("--outputdir") + 1]
            with open(os.path.join(out, "sliced.gcode.3mf"), "wb") as f:
                f.write(project({}))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(server.subprocess, "run", side_effect=fake), patch.object(server, "heal", side_effect=lambda d: d), \
                patch.object(server, "conversion", return_value=([], "")), patch.object(server, "check_safe"), \
                patch.object(server, "replace_filaments", return_value=(["--x"], applied)) as replaced, \
                patch.object(server, "check_applied_filaments"), patch.object(server, "summary", return_value={}):
            _, info = server.slice_3mf(project(cfg), 1, target=A1, filaments=[{"type": "PETG", "id": "", "color": ""}])
        replaced.assert_called_once()
        self.assertEqual((applied, "bambu"), (info["applied_filaments"], info["engine"]))

if __name__ == "__main__":
    unittest.main()
