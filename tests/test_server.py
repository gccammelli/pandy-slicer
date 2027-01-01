"""Tests for Pandy Slicer's own logic (no Bambu Studio needed): python3 -m unittest discover tests"""
import importlib.util
import io
import json
import os
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("server", os.path.join(HERE, "..", "pandy_slicer", "server.py"))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

START = "G28\nM1002 gcode_claim_action : 2\nG29\n"


def zip_of(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(name, body if isinstance(body, bytes) else body.encode())
    return buf.getvalue()


def gcode(start: str) -> str:
    return start + "; CHANGE_LAYER\nG1 Z0.2\nG1 X1 E1\n"


class SafetyTest(unittest.TestCase):
    def test_refuses_a_file_without_the_start_sequence(self):
        placeholder = zip_of({"Metadata/plate_1.gcode": gcode("G28 ; home all axes\nG1 Z5 F5000\n")})
        with self.assertRaises(RuntimeError):
            server.check_safe(placeholder)

    def test_refuses_a_file_without_a_sliced_plate(self):
        for files in ({}, {"Metadata/slice_info.config": "<config/>"}, {"Metadata/plate_1.png": "x", "plate_1.gcode": gcode(START)}):
            with self.subTest(files=list(files)), self.assertRaisesRegex(RuntimeError, "without a sliced plate"):
                server.check_safe(zip_of(files))

    def test_accepts_bambus_start_sequence(self):
        server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START)}))

    def test_accepts_an_indented_start_sequence(self):
        """The X2D's: every G28 in Bambu's template is indented."""
        server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode("  M1002 gcode_claim_action : 13\n  G28 X T300 R\n  G28 Z P0 T400\n")}))
        with self.assertRaises(RuntimeError):
            server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode("  M1002 gcode_claim_action : 13\n  ; G28 X\n")}))

    def test_refuses_an_indented_temperature_beyond_the_limits(self):
        with self.assertRaises(RuntimeError):
            server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START + "  M104 S999\n")}))

    def test_other_g29_commands_are_no_bed_leveling(self):
        """G29.1 only shifts the height, G29.2 only switches the mesh."""
        for command in ("G29.1 Z0.02", "G29.2 S1", "  G29.1 Z0", "G290", "M1002.1"):
            with self.subTest(command), self.assertRaises(RuntimeError):
                server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(f"G28\n{command}\n")}))
        with self.assertRaises(RuntimeError):
            server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode("G28.1\nG29\n")}))
        for command in ("G29", "G29 A1 X10 Y10 I100 J100", "\tG29", "G29;", "M1002 gcode_claim_action : 1"):
            with self.subTest(command):
                server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(f"G28\n{command}\n")}))

    def test_the_x2d_p2s_h3c_and_p3c_get_an_ftp_address(self):
        for printer in ("Bambu Lab X2D 0.4 nozzle", "Bambu Lab P2S 0.4 nozzle", "Bambu Lab P2S 0.6 nozzle", "Bambu Lab X2D", "Bambu Lab P2S", "Bambu Lab H3C 0.4 nozzle", "Bambu Lab P3C 0.4 nozzle"):
            self.assertEqual("ftp:///cache/Cube.gcode.3mf", server.print_path("cache/Cube.gcode.3mf", printer))
        for printer in ("", "Bambu Lab P1S 0.4 nozzle", "Bambu Lab H2D 0.4 nozzle", "Bambu Lab H2S 0.4 nozzle", "Bambu Lab P2SX 0.4 nozzle", "P2S"):
            self.assertEqual("cache/Cube.gcode.3mf", server.print_path("cache/Cube.gcode.3mf", printer))

    def test_the_printer_a_sliced_file_is_for(self):
        def sliced(config):
            return zip_of({"Metadata/project_settings.config": config})
        self.assertEqual("Bambu Lab P2S", server.sliced_for(sliced('{"printer_model": "Bambu Lab P2S"}')))
        for file in (b"sliced", zip_of({"a": "b"}), sliced("{}"), sliced("[]"), sliced("no json"), sliced(b"\xff\xfe\xfa"), sliced('{"printer_model": ["Bambu Lab P2S"]}')):
            self.assertEqual("", server.sliced_for(file))

    def test_a_sliced_file_that_names_no_model_names_its_preset(self):
        def sliced(**settings):
            return server.sliced_for(zip_of({"Metadata/project_settings.config": json.dumps(settings)}))
        preset = "Bambu Lab P2S 0.4 nozzle"
        for settings in ({"printer_model": "", "printer_settings_id": preset}, {"printer_settings_id": preset},
                         {"printer_model": "", "printer_settings_id": "My P2S", "inherits_group": ["0.20mm", "", preset]},
                         {"printer_settings_id": "My P2S", "inherits_group": "0.20mm;;" + preset}):
            with self.subTest(settings):
                self.assertEqual(preset, sliced(**settings))
        self.assertEqual("Bambu Lab X1 Carbon", sliced(printer_model="Bambu Lab X1 Carbon", printer_settings_id=preset))
        for settings in ({"printer_settings_id": "My P2S"}, {"inherits_group": []}, {"inherits_group": [preset, ""]}, {"inherits_group": 5}):
            with self.subTest(settings):
                self.assertEqual("", sliced(**settings))

    def test_refuses_temperatures_beyond_the_printers_limits(self):
        with self.assertRaises(RuntimeError):
            server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START + "M104 S999\n")}))
        with self.assertRaises(RuntimeError):
            server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START) + "M190 S150\n"}))
        server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START + "M104 S220\nM140 S55\nM1002 S999\n; M104 S999\n")}))

    def test_temperatures_count_as_printers_read_them(self):
        for line in ("M0104 S400", "N5 M104 S400", "n5m0104 s400", "M109 R400", "M109 S200 R400", "M620.1 E F300 T400", "M620.10 A1 T360", "M620.01 T400", "M620.010 T400", "M191 R80", "M109.1 S400", "M104 S200 S400", "M104 S400 S200", " M104 S400", "\tm104 s400", "m190 S150", "M109 R1 s351"):
            with self.subTest(line=line), self.assertRaisesRegex(RuntimeError, "beyond the printer's limit"):
                server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START) + line + "\n"}))
        for line in ("M104 S4\u06600", "M104 S4e2", "M190 S1,5", "m109 s 400", "M104 S -5", "M104 T0S400", "M104S400", "M104 S200 S4x", "M104 S200 400", "M109.1S200", "M0104 S 400", "N5 M104S400", "N5M104 T0S400", "M620.1 E F300T400", "M140 S0x60", "; a\rM104 S4_00"):
            with self.subTest(line=line), self.assertRaisesRegex(RuntimeError, "to a temperature Pandy Slicer can't read"):
                server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START) + line + "\n"}))
        for line in (" m104 s220", "M620.1 E F523 T240", "M620.10 A1 F523 L101.089 H0.4 T350", "M620.11 S1 I0 E-18 T900", "N5 M106 S400", "M109 S200 R210", "M620 S400", "M109.1 S200", "M104 S", "M109 S25 H220 A", "M104 S200 S210", "M104 S50 N0 I1 C L2 G W", "M109 S T1", "M104 S*71", " ; m104 s400", "M1040 S999", "M104 S220.", "M109 S+220.5 T1", "M104 S220*71", "M190 D35", "M104 O-80 A", "M104 S220 ; S400"):
            with self.subTest(line=line):
                server.check_safe(zip_of({"Metadata/plate_1.gcode": gcode(START) + line + "\n"}))

    def test_a_check_that_fails_says_so_and_refuses(self):
        real = (server.subprocess.run, server.conversion, server.sequence.problems)
        def fake(cmd, **kw):
            with open(os.path.join(cmd[cmd.index("--outputdir") + 1], "sliced.gcode.3mf"), "wb") as f:
                f.write(sliced)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        def broken(error):
            def problems(g):
                raise error
            return problems
        server.conversion, server.subprocess.run = lambda data, target, *rest: ([], ""), fake
        body = zip_of({"Metadata/project_settings.config": "{}"})
        try:
            for error in (KeyError("x"), zipfile.BadZipFile("x"), ValueError("x"), RuntimeError("refused"), None):
                sliced = zip_of({"Metadata/plate_1.gcode": gcode(START)})
                server.sequence.problems = broken(error) if error else real[2]
                h = server.Handler.__new__(server.Handler)
                h.path, h.client_address, h.sent = "/slice?plate=1", (server.INGRESS_PROXY, 1), []
                h.headers, h.rfile = {"Content-Length": str(len(body))}, io.BytesIO(body)
                h._json = lambda code, obj: h.sent.append((code, obj))
                h._send = lambda code, *rest: h.sent.append((code, {}))
                h.do_POST()
                with self.subTest(error=error):
                    self.assertEqual(422 if error else 200, h.sent[0][0])
                    if isinstance(error, RuntimeError):
                        self.assertEqual("refused", h.sent[0][1]["error"])
                    elif error:
                        self.assertIn(f"couldn't check the sliced file for collisions, so it isn't safe to print ({type(error).__name__})", h.sent[0][1]["error"])
        finally:
            server.subprocess.run, server.conversion, server.sequence.problems = real

    def test_refuses_a_zip_that_unpacks_too_large(self):
        old, server.MAX_UNZIPPED = server.MAX_UNZIPPED, 10
        try:
            with self.assertRaises(RuntimeError):
                server.check_zip(zip_of({"a": "x" * 100}))
        finally:
            server.MAX_UNZIPPED = old

    def test_names_are_safe(self):
        self.assertEqual("Cube + Sphere.gcode.3mf", server.safe_name("../Cube + Sphere.3mf"))
        self.assertEqual("a_b.gcode.3mf", server.safe_name("a;b.gcode.3mf"))


class PresetsTest(unittest.TestCase):
    """A tiny copy of Bambu Studio's profile folders: an X1C preset with its start G-code in an included template."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bbl = self.tmp.name
        for d in ("machine", "process", "filament"):
            os.makedirs(os.path.join(bbl, d))
        def write(path, obj):
            with open(os.path.join(bbl, path), "w") as f:
                json.dump(obj, f)
        write("machine/Bambu Lab X1 Carbon 0.4 nozzle.json", {"name": "Bambu Lab X1 Carbon 0.4 nozzle", "inherits": "base",
              "include": ["X1C start"], "default_print_profile": "0.20mm Standard @BBL X1C"})
        write("machine/X1C start.json", {"name": "X1C start", "machine_start_gcode": START * 10})
        write("process/0.20mm Standard @BBL X1C.json", {"name": "0.20mm Standard @BBL X1C"})
        write("filament/Bambu PLA Basic @BBL X1C.json", {"name": "Bambu PLA Basic @BBL X1C", "inherits": "Bambu PLA Basic @base", "filament_flow_ratio": ["0.98"]})
        write("filament/Bambu PLA Basic @base.json", {"name": "Bambu PLA Basic @base", "filament_density": ["1.26"], "filament_flow_ratio": ["1"], "filament_colour": ["#00AE42"]})
        write("filament/Bambu PETG Basic @BBL X1C.json", {"name": "Bambu PETG Basic @BBL X1C", "filament_type": ["PETG"], "filament_density": ["1.27"]})
        write("filament/Generic TPU @BBL X1C.json", {"name": "Generic TPU @BBL X1C", "filament_type": ["TPU"]})
        self.saved = (server.BBL, server.PROFILES)
        server.BBL, server.PROFILES = bbl, os.path.join(bbl, "machine")

    def tearDown(self):
        server.BBL, server.PROFILES = self.saved
        self.tmp.cleanup()

    def project(self, **cfg):
        return zip_of({"Metadata/project_settings.config": json.dumps(cfg)})

    def test_fills_in_missing_start_gcode(self):
        healed = server.heal(self.project(printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle", machine_start_gcode="G28"))
        cfg = json.loads(zipfile.ZipFile(io.BytesIO(healed)).read("Metadata/project_settings.config"))
        self.assertIn("M1002", cfg["machine_start_gcode"])

    def test_converts_a_profile_keeping_the_designers_settings(self):
        p = self.project(printer_settings_id="Bambu Lab A1 0.4 nozzle", print_settings_id="0.20mm Standard @BBL A1",
                         filament_settings_id=["Bambu PLA Basic @BBL A1"], enable_support="1",
                         different_settings_to_system=["enable_support", "", ""])
        args, source = server.conversion(p, "Bambu Lab X1 Carbon 0.4 nozzle")
        self.assertEqual("Bambu Lab A1 0.4 nozzle", source)
        machine_file, process_file = args[1].split(";")
        with open(machine_file) as f:
            self.assertIn("M1002", json.load(f)["machine_start_gcode"])  # templates merged in
        with open(process_file) as f:
            process = json.load(f)
        self.assertEqual("0.20mm Standard @BBL X1C", process["inherits"])
        self.assertEqual("1", process["enable_support"])
        self.assertEqual(["Bambu Lab X1 Carbon 0.4 nozzle"], process["compatible_printers"])
        self.assertIn("--load-filaments", args)

    def test_replaces_the_projects_own_printer_gcode(self):
        healed = server.heal(self.project(printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle", machine_start_gcode="M104 S999\n" * 50))
        cfg = json.loads(zipfile.ZipFile(io.BytesIO(healed)).read("Metadata/project_settings.config"))
        self.assertNotIn("S999", cfg["machine_start_gcode"])

    def test_preset_names_cannot_leave_the_profiles_folder(self):
        with open(os.path.join(self.tmp.name, "secret.json"), "w") as f:
            json.dump({"machine_start_gcode": "leak"}, f)
        for name in ("../secret", "/etc/passwd", "..", ".hidden", ""):
            self.assertIsNone(server.preset_path(server.PROFILES, name))
        self.assertEqual({}, server.system_gcodes("../secret"))
        with self.assertRaises(RuntimeError):
            server.conversion(self.project(printer_settings_id="Bambu Lab A1 0.4 nozzle"), "../secret")

    def test_a_plain_model_gets_the_chosen_filament_in_the_chosen_colour(self):
        def loaded(kind, color=""):
            args, _ = server.conversion(server.as_project(zip_of({"3D/3dmodel.model": "<model/>"})), "Bambu Lab X1 Carbon 0.4 nozzle", kind, color)
            with open(args[args.index("--load-filaments") + 1]) as f:
                return json.load(f)
        pla = loaded("")  # nothing chosen: Bambu PLA Basic, its inherited values merged in
        self.assertEqual(["1.26"], pla["filament_density"])
        self.assertEqual(["0.98"], pla["filament_flow_ratio"])  # the printer's own override wins
        self.assertNotIn("inherits", pla)
        self.assertEqual(["#00AE42"], pla["filament_colour"])
        petg = loaded("PETG", "#ff0000")
        self.assertEqual(["PETG"], petg["filament_type"])
        self.assertEqual(["#FF0000"], petg["filament_colour"])
        self.assertEqual(["TPU"], loaded("TPU")["filament_type"])  # no Bambu one: the generic preset
        with self.assertRaisesRegex(RuntimeError, "no PA-CF rm -rf settings"):  # never another material's instead
            loaded("PA-CF; rm -rf /", "red")

    X1C = "Bambu Lab X1 Carbon 0.4 nozzle"

    def spool_presets(self):
        def write(name, **preset):
            with open(os.path.join(server.BBL, "filament", f"{name}.json"), "w") as f:
                json.dump({"name": name, **preset}, f)
        for name, preset_id, kind in (("Generic PETG", "GFG99", "PETG"), ("Bambu PETG HF @BBL X1C", "GFG02", "PETG"),
                                      ("Bambu Support For PLA @BBL X1C", "GFS02", "PLA"), ("Bambu PLA Basic @BBL X1C", "GFA00", "PLA")):
            write(f"{name} root", filament_id=preset_id, filament_type=[kind], nozzle_temperature=["255"])
            write(name, inherits=f"{name} root", instantiation="true", compatible_printers=[self.X1C])
        write("Generic ABS", filament_id="GFB99", filament_type=["ABS"], instantiation="true", compatible_printers=["Bambu Lab A1 0.4 nozzle"])
        write("broken", instantiation="true", inherits="broken")

    def test_a_spool_gets_its_own_preset_or_its_materials_and_never_another(self):
        self.spool_presets()
        with open(os.path.join(server.BBL, "filament", "unreadable.json"), "w") as f:
            f.write("{")
        self.assertEqual("Bambu PETG HF @BBL X1C", server.spool_preset(self.X1C, "PETG", "GFG02")["name"])
        self.assertEqual("Generic PETG", server.spool_preset(self.X1C, "petg", "P1234567")["name"])  # the user's own filament
        self.assertEqual("Bambu PLA Basic @BBL X1C", server.spool_preset(self.X1C, "PLA")["name"])
        self.assertEqual("Bambu Support For PLA @BBL X1C", server.spool_preset(self.X1C, "PLA-S", "GFS02")["name"])
        self.assertEqual("Generic PETG", server.spool_preset(self.X1C, "PETG", "GFA00")["name"])  # an ID that contradicts the material
        for kind, preset_id in (("ABS", ""), ("ABS", "GFB99"), ("PLA-S", ""), ("ABS", "GFA00")):  # another printer's, or none
            with self.assertRaisesRegex(RuntimeError, f"no {kind} settings"):
                server.spool_preset(self.X1C, kind, preset_id)

    def test_only_the_chosen_filaments_are_replaced(self):
        self.spool_presets()
        cfg = {"filament_settings_id": ["Bambu PLA Basic @BBL X1C", "Designer's own"]}
        petg = {"type": "PETG", "id": "GFG02", "color": "#FF0000"}
        args, applied = server.replace_filaments(cfg, [], self.X1C, [None, petg])
        kept, replaced = args[args.index("--load-filaments") + 1].split(";")
        self.assertEqual("", kept)
        with open(replaced) as f:
            preset = json.load(f)
        self.assertEqual(("pandy filament 2", ["255"], ["PETG"], ["#FF0000"]), tuple(preset[k] for k in ("name", "nozzle_temperature", "filament_type", "filament_colour")))
        self.assertEqual([None, {**petg, "preset": "Bambu PETG HF @BBL X1C"}], applied)
        # A project converted for another printer keeps the converted preset of the filament that stays.
        args, _ = server.replace_filaments(cfg, ["--load-settings", "a;b", "--load-filaments", "one.json;two.json"], self.X1C, [petg, None])
        self.assertEqual(["--load-settings", "a;b", "--load-filaments"], args[:3])
        self.assertTrue(args[3].endswith("pandy filament 1.json;two.json"))
        with self.assertRaisesRegex(RuntimeError, "has 2 filaments, but 1"):
            server.replace_filaments(cfg, [], self.X1C, [petg])

    def test_new_colours_or_filaments_get_new_purge_volumes(self):
        self.spool_presets()
        cfg = {"filament_settings_id": ["a", "b"], "filament_colour": ["#FFFFFF", "#0000FF"],
               "filament_ids": ["GFG02", "GFA00"], "filament_type": ["PETG", "PLA"]}
        same = {"type": "PETG", "id": "GFG02", "color": "#FFFFFF"}

        def told(spool):
            args, _ = server.replace_filaments(cfg, [], self.X1C, [spool, None])
            return [a for a in args if a.startswith("--filament-colour")]

        self.assertEqual(["--filament-colour=#000000;#0000FF"], told({**same, "color": "#000000"}))
        # A colour the project leaves empty: the chosen spool fills it, and nothing is said while one is still missing.
        cfg["filament_colour"] = ["", "#0000FF"]
        self.assertEqual(["--filament-colour=#FFFFFF;#0000FF"], told(same))
        cfg["filament_colour"] = ["#FFFFFF", ""]
        self.assertEqual([], told({**same, "color": "#000000"}))
        cfg["filament_colour"] = ["#FFFFFF", "#0000FF"]
        # The designer's volumes stay for the very same filament in the same colour, or without a colour of its own.
        for color in ("#FFFFFF", ""):
            self.assertEqual([], told({**same, "color": color}), color)
        # Another filament ID, or none, or another material: the same colour needs new volumes, too.
        for other in ({**same, "id": "GFG99"}, {**same, "id": ""}, {**same, "type": "PLA"}):
            self.assertEqual(["--filament-colour=#FFFFFF;#0000FF"], told(other), other)

    def test_a_converted_filament_that_stays_is_written_out_in_full(self):
        self.spool_presets()
        cfg = {"filament_settings_id": ["a", "b"]}
        petg = {"type": "PETG", "id": "GFG02", "color": "#FF0000"}
        converted = os.path.join(server.BBL, "filament", "Generic PETG.json")
        # The values of printers with two nozzles come from an "include" template.
        for name, preset in (("two nozzles", {"filament_preheat_temperature_delta": ["10"]}),
                             ("Generic PETG", {"inherits": "Generic PETG root", "include": ["two nozzles"], "instantiation": "true"})):
            with open(os.path.join(server.BBL, "filament", f"{name}.json"), "w") as f:
                json.dump({"name": name, **preset}, f)
        args, _ = server.replace_filaments(cfg, ["--load-filaments", f"one.json;{converted}"], self.X1C, [petg, None])
        with open(args[1].split(";")[1]) as f:
            kept = json.load(f)
        self.assertEqual(("pandy kept filament 2", "GFG99", ["255"]), (kept["name"], kept["filament_id"], kept["nozzle_temperature"]))
        self.assertNotIn("inherits", kept)
        self.assertNotIn("include", kept)
        self.assertEqual(["10"], kept["filament_preheat_temperature_delta"])

    def test_the_prime_tower_choice_is_kept_when_filaments_are_loaded(self):
        loaded, two = ["--load-filaments", "a.json;b.json"], {"filament_settings_id": ["a", "b"]}
        for tower in ("1", "0"):
            self.assertEqual([*loaded, f"--enable-prime-tower={tower}"], server.keep_prime_tower({**two, "enable_prime_tower": tower}, loaded))
        # One filament has a tower too, for a smooth time-lapse.
        self.assertEqual([*loaded, "--enable-prime-tower=1"], server.keep_prime_tower({"filament_settings_id": ["a"], "enable_prime_tower": "1"}, loaded))
        # Nothing is said when no filament is loaded, or when the project doesn't say.
        self.assertEqual([], server.keep_prime_tower({**two, "enable_prime_tower": "1"}, []))
        self.assertEqual(loaded, server.keep_prime_tower(two, loaded))

    def test_a_designers_own_printer_is_the_system_one_of_its_model(self):
        with open(os.path.join(server.PROFILES, f"{self.X1C}.json"), "w") as f:
            json.dump({"name": self.X1C}, f)
        self.assertEqual(self.X1C, server.system_printer({"printer_settings_id": self.X1C}))
        self.assertEqual(self.X1C, server.system_printer({"printer_settings_id": "My X1C", "printer_model": "Bambu Lab X1 Carbon", "printer_variant": "0.4"}))
        with self.assertRaisesRegex(RuntimeError, "doesn't know the project's printer My X1C"):
            server.system_printer({"printer_settings_id": "My X1C"})

    def test_the_filaments_parameter_is_checked(self):
        self.assertEqual([], server.parse_filaments(""))
        self.assertEqual([], server.parse_filaments("[null, null]"))
        self.assertEqual([None, {"type": "PETG", "id": "", "color": "#FFAA00"}], server.parse_filaments('[null, {"type": "PETG", "color": "#ffaa00"}]'))
        for bad in ("{}", "x", "[1]", '[{"id": "GFG99"}]', '[{"type": "../x"}]', '[{"type": "PETG", "color": "red"}]', '[{"type": "PETG", "id": "a/b"}]',
                    '[{"type": ["PETG"]}]', '[{"type": "PETG", "temp": "1"}]', "[" * 5000, "[" + ",".join(["null"] * 33) + "]", " " * 9000):
            with self.assertRaises(ValueError, msg=bad[:40]):
                server.parse_filaments(bad)

    def test_a_slice_that_ignored_the_chosen_filament_is_refused(self):
        applied = [None, {"type": "PETG", "preset": "Generic PETG"}]
        server.check_applied_filaments(self.project(filament_settings_id=["x", "pandy filament 2"]), applied)
        server.check_applied_filaments(b"", [])
        for used in ({"filament_settings_id": ["x", "Bambu PLA Basic @BBL X1C"]}, {"filament_settings_id": ["pandy filament 2"]}, {}):
            with self.assertRaisesRegex(RuntimeError, "didn't use"):
                server.check_applied_filaments(self.project(**used), applied)

    def test_the_chosen_build_plate_reaches_the_slicers_settings(self):
        for bed, expected in (("textured_plate", "Textured PEI Plate"), ("auto", None)):
            args, _ = server.conversion(server.as_project(zip_of({"3D/3dmodel.model": "<model/>"}), bed), "Bambu Lab X1 Carbon 0.4 nozzle")
            with open(args[1].split(";")[1]) as f:
                self.assertEqual(expected, json.load(f).get("curr_bed_type"))

    def test_the_chosen_build_plate_is_written_into_a_plain_model(self):
        cfg = lambda bed: json.loads(zipfile.ZipFile(io.BytesIO(server.as_project(zip_of({"3D/3dmodel.model": "<model/>"}), bed))).read("Metadata/project_settings.config"))
        self.assertEqual("Textured PEI Plate", cfg("textured_plate")["curr_bed_type"])
        self.assertNotIn("curr_bed_type", cfg("auto"))

    def test_same_printer_needs_no_conversion(self):
        self.assertEqual(([], None), server.conversion(self.project(printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle"),
                                                       "Bambu Lab X1 Carbon 0.4 nozzle"))

    def test_minimal_project_backfills_missing_base_preset_keys_and_preserves_overrides(self):
        with open(os.path.join(server.PROFILES, "base.json"), "w") as f:
            json.dump({"name": "base", "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256"}, f)
        with open(os.path.join(server.PROFILES, "Bambu Lab X1 Carbon 0.4 nozzle.json"), "w") as f:
            json.dump({"name": "Bambu Lab X1 Carbon 0.4 nozzle", "inherits": "base", "include": ["X1C start"],
                       "default_print_profile": "0.20mm Standard @BBL X1C", "nozzle_diameter": ["0.4"]}, f)
        with open(os.path.join(server.BBL, "process", "0.20mm Standard @BBL X1C.json"), "w") as f:
            json.dump({"name": "0.20mm Standard @BBL X1C", "wall_loops": "2", "sparse_infill_pattern": "grid", "layer_height": "0.20"}, f)
        with open(os.path.join(server.BBL, "filament", "Bambu PLA Basic @BBL X1C.json"), "w") as f:
            json.dump({"name": "Bambu PLA Basic @BBL X1C", "inherits": "Bambu PLA Basic @base", "filament_id": "GFA00",
                       "filament_flow_ratio": ["0.98", "0.98"]}, f)
        minimal = self.project(
            printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle",
            print_settings_id="0.20mm Standard @BBL X1C",
            filament_settings_id=["Bambu PLA Basic @BBL X1C"],
            filament_colour=["#F2C81E"],
            wall_loops="3",
            sparse_infill_pattern="gyroid",
        )
        healed = server.heal(minimal)
        cfg = json.loads(zipfile.ZipFile(io.BytesIO(healed)).read("Metadata/project_settings.config"))
        self.assertEqual(["0.4"], cfg["nozzle_diameter"])
        self.assertEqual("256", cfg["printable_height"])
        self.assertEqual(["GFA00"], cfg["filament_ids"])
        self.assertEqual(["0.98"], cfg["filament_flow_ratio"])
        self.assertEqual(["1.26"], cfg["filament_density"])
        self.assertEqual("3", cfg["wall_loops"])
        self.assertEqual("gyroid", cfg["sparse_infill_pattern"])
        self.assertEqual("0.20", cfg["layer_height"])
        self.assertEqual(["#F2C81E"], cfg["filament_colour"])
        self.assertIn("M1002", cfg["machine_start_gcode"])
        self.assertNotIn("inherits", cfg)
        self.assertNotIn("filament_id", cfg)
        self.assertEqual("sparse_infill_pattern;wall_loops", cfg["different_settings_to_system"][0])

        # Multi-filament minimal project preserves per-slot array lengths.
        with open(os.path.join(server.BBL, "filament", "Bambu PETG Basic @BBL X1C.json"), "w") as f:
            json.dump({"name": "Bambu PETG Basic @BBL X1C", "filament_id": "GFG02", "filament_type": ["PETG"],
                       "filament_flow_ratio": ["0.95", "0.95"]}, f)
        multi = self.project(
            printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle",
            print_settings_id="0.20mm Standard @BBL X1C",
            filament_settings_id=["Bambu PLA Basic @BBL X1C", "Bambu PETG Basic @BBL X1C"],
            wall_loops="3",
        )
        multi_cfg = json.loads(zipfile.ZipFile(io.BytesIO(server.heal(multi))).read("Metadata/project_settings.config"))
        self.assertEqual(["GFA00", "GFG02"], multi_cfg["filament_ids"])
        self.assertEqual(["0.98", "0.95"], multi_cfg["filament_flow_ratio"])
        self.assertEqual(["wall_loops", "", "", ""], multi_cfg["different_settings_to_system"])

        # Complete project with system start G-code round-trips byte-identically through heal().
        complete = self.project(
            printer_settings_id="Bambu Lab X1 Carbon 0.4 nozzle",
            print_settings_id="0.20mm Standard @BBL X1C",
            filament_settings_id=["Bambu PLA Basic @BBL X1C"],
            nozzle_diameter=["0.4"],
            printable_height="256",
            printable_area=["0x0", "256x0", "256x256", "0x256"],
            filament_ids=["GFA00"],
            machine_start_gcode=START * 10,
        )
        self.assertEqual(complete, server.heal(complete))


class PicturesTest(unittest.TestCase):
    def test_keeps_the_projects_plate_pictures(self):
        source = zip_of({"Metadata/plate_1.png": b"png", "Metadata/pick_1.png": b"pick", "3D/model": "x"})
        sliced = zip_of({"Metadata/plate_1.gcode": gcode(START)})
        names = zipfile.ZipFile(io.BytesIO(server.keep_pictures(source, sliced))).namelist()
        self.assertIn("Metadata/plate_1.png", names)
        self.assertIn("Metadata/pick_1.png", names)
        self.assertNotIn("3D/model", names)



class TokenTest(unittest.TestCase):
    def authorized(self, ip, header=""):
        h = server.Handler.__new__(server.Handler)
        h.client_address, h.headers, h.sent = (ip, 1), {"Authorization": header}, []
        h._json = lambda code, obj: h.sent.append(code)
        return h._authorized()

    def test_token_is_required_directly_but_not_through_home_assistant(self):
        old, server.TOKEN = server.TOKEN, "secret"
        try:
            self.assertFalse(self.authorized("203.0.113.9"))
            self.assertTrue(self.authorized("203.0.113.9", "Bearer secret"))
            self.assertTrue(self.authorized(server.INGRESS_PROXY))
            self.assertFalse(self.authorized("203.0.113.9", "Bearer secreT"))
        finally:
            server.TOKEN = old

    def test_without_a_token_only_home_assistant_is_let_in(self):
        old, server.TOKEN = server.TOKEN, ""
        try:
            self.assertFalse(self.authorized("10.20.30.40"))
            self.assertFalse(self.authorized("10.20.30.40", "Bearer "))
            self.assertTrue(self.authorized(server.INGRESS_PROXY))
        finally:
            server.TOKEN = old



class PlainModelTest(unittest.TestCase):
    """A plain 3MF (an STL wrapped by Pandy, or a Thingiverse/Printables 3MF) has no settings of its own."""
    MODEL = {"3D/3dmodel.model": "<model/>"}

    def test_a_plain_3mf_needs_a_printer_to_slice_for(self):
        h = server.Handler.__new__(server.Handler)
        body = zip_of(self.MODEL)
        h.path, h.client_address, h.sent = "/slice?plate=1", (server.INGRESS_PROXY, 1), []
        h.headers, h.rfile = {"Content-Length": str(len(body))}, io.BytesIO(body)
        h._json = lambda code, obj: h.sent.append((code, obj))
        h.do_POST()
        self.assertEqual(422, h.sent[0][0])
        self.assertIn("Choose a printer", h.sent[0][1]["error"])

    def test_it_gets_empty_project_settings_and_is_arranged_on_the_bed(self):
        self.assertTrue(server.bare_model(zip_of(self.MODEL)))
        project = server.as_project(zip_of(self.MODEL))
        self.assertFalse(server.bare_model(project))
        cfg = json.loads(zipfile.ZipFile(io.BytesIO(project)).read("Metadata/project_settings.config"))
        self.assertEqual({"printer_settings_id": "", "print_settings_id": "", "filament_settings_id": []}, cfg)
        self.assertFalse(server.bare_model(zip_of({"Metadata/project_settings.config": "{}"})))
        seen = []
        real = (server.subprocess.run, server.conversion, server.check_safe)
        server.conversion = lambda data, target, *rest: (["--load-settings", "x"], "")
        server.check_safe = lambda sliced: None
        def fake(cmd, **kw):
            seen.append(cmd)
            out = os.path.join(cmd[cmd.index("--outputdir") + 1], "sliced.gcode.3mf")
            with open(out, "wb") as f:
                f.write(zip_of({"Metadata/plate_1.gcode": gcode(START)}))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        server.subprocess.run = fake
        try:
            server.slice_3mf(zip_of(self.MODEL), 1, "Bambu Lab X1 Carbon 0.4 nozzle")
            server.slice_3mf(zip_of({"Metadata/project_settings.config": "{}"}), 1, "Bambu Lab X1 Carbon 0.4 nozzle")
        finally:
            server.subprocess.run, server.conversion, server.check_safe = real
        self.assertIn("--arrange", seen[0])
        self.assertNotIn("--arrange", seen[1])


class UploadTest(unittest.TestCase):
    def test_printer_upload_is_refused_outside_home_assistant(self):
        old, server.TOKEN = server.TOKEN, "secret"
        try:
            h = server.Handler.__new__(server.Handler)
            h.path, h.client_address, h.sent = "/slice?plate=1&upload=1", ("10.20.30.40", 1), []
            h.headers = {"Authorization": "Bearer secret", "Content-Length": "4", "X-Printer-Code": "12345678"}
            h.rfile = io.BytesIO(b"PK..")
            h._json = lambda code, obj: h.sent.append((code, obj))
            h.do_POST()
            self.assertEqual(400, h.sent[0][0])
            self.assertEqual(b"PK..", h.rfile.read())  # refused before reading the body
        finally:
            server.TOKEN = old


if __name__ == "__main__":
    unittest.main()

