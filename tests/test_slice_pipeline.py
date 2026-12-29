"""Exercise slicing and HTTP errors with synthetic projects and no printer access."""
import io
import json
import os
import subprocess
import time
import tracemalloc
import unittest
import zipfile
from unittest.mock import Mock, patch

from test_server import START, gcode, server, zip_of


class SlicePipelineTest(unittest.TestCase):
    def test_version_handles_missing_and_unrecognised_studio(self):
        for text, expected in (("BambuStudio-2.3.1.50", "2.3.1.50"), ("other", "unknown")):
            with self.subTest(text=text), patch.object(server.subprocess, "run", return_value=Mock(stdout=text)):
                self.assertEqual(expected, server.version())
        with patch.object(server.subprocess, "run", side_effect=OSError("not installed")):
            self.assertIn("not installed", server.version())

    def test_bed_override_only_changes_selected_plate_and_preserves_other_files(self):
        source = zip_of({
            "Metadata/model_settings.config": '<config><plate><metadata key="plater_id" value="1"/><metadata key="curr_bed_type" value="Cool Plate"/></plate><plate><metadata key="plater_id" value="2"/></plate></config>',
            "Metadata/project_settings.config": '{"name":"test"}',
            "3D/model": b"original",
        })
        with zipfile.ZipFile(io.BytesIO(server.set_bed_type(source, 1, "textured_plate"))) as z:
            model = z.read("Metadata/model_settings.config").decode()
            self.assertEqual(1, model.count("Textured PEI Plate"))
            self.assertEqual("Textured PEI Plate", json.loads(z.read("Metadata/project_settings.config"))["curr_bed_type"])
            self.assertEqual(b"original", z.read("3D/model"))
        with zipfile.ZipFile(io.BytesIO(server.set_bed_type(source, 0, "hot_plate"))) as z:
            self.assertEqual(2, z.read("Metadata/model_settings.config").count(b"High Temp Plate"))
        self.assertEqual(source, server.set_bed_type(source, 9, "cool_plate"))
        self.assertEqual(source, server.set_bed_type(source, 1, "unknown"))
        for broken in (b"not zip", zip_of({}), zip_of({"Metadata/model_settings.config": b"\xff"})):
            self.assertEqual(broken, server.set_bed_type(broken, 1, "cool_plate"))

    def test_bed_override_survives_invalid_or_absent_project_settings(self):
        for cfg in (b"invalid json", b"[]", b"\xff"):
            source = zip_of({"Metadata/model_settings.config": '<plate><metadata key="plater_id" value="1"/></plate>', "Metadata/project_settings.config": cfg})
            with zipfile.ZipFile(io.BytesIO(server.set_bed_type(source, 1, "cool_plate"))) as z:
                self.assertIn(b"Cool Plate", z.read("Metadata/model_settings.config"))
                self.assertEqual(cfg, z.read("Metadata/project_settings.config"))

    def test_parts_bambu_studio_would_print_as_solid_are_refused_before_slicing(self):
        def part(kind, old=False):
            return f'<part id="1" subtype="normal_part"><metadata key="part_type" value="{kind}"/></part>' if old else f'<part id="1" subtype="{kind}"/>'

        def plate(number, *objects):
            instances = "".join(f'<model_instance><metadata key="object_id" value="{i}"/></model_instance>' for i in objects)
            return f'<plate><metadata key="plater_id" value="{number}"/>{instances}</plate>'

        def bambu(first, second="", plates=plate(1, 1) + plate(2, 2)):
            return {"Metadata/model_settings.config": f'<config><object id="1">{first}</object><object id="2">{second}</object>{plates}</config>'}

        def prusa(volume):
            return {"Metadata/Slic3r_PE_model.config": f'<config><object id="1"><volume firstid="0" lastid="11"/><volume firstid="12" lastid="23">{volume}</volume></object></config>'}

        def kind(value):
            return f'<metadata type="volume" key="volume_type" value="{value}"/>'

        def copies(application="", count=2):
            made = f'<metadata name="Application">{application}</metadata>' if application else ""
            return {"3D/3dmodel.model": f'<model>{made}<resources/><build>{"""<item objectid="1"/>""" * count}<item objectid="2"/></build></model>'}

        def rels(target):
            return f'<Relationships><Relationship Target="/a.png" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/><Other Target="/3D/3dmodel.model" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/><Relationship Target="/3D/3dmodel.model" Type="3dmodel"/><Relationship Target="{target}" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'

        own = '<metadata name="Application">BambuStudio-02.09.02.65</metadata>'
        hiding = [
            '<model><build><item objectid="1"/></build><!--<build><item objectid="8"/>--></model>',
            '<model><resources><object id="10"><components><component objectid="1"/></components></object></resources><build><item objectid="10"/></build></model>',
            '<model><resources><object id="1"/></resources><build><item objectid="10"/></build></model>',
            '<model><build><item objectid="&#49;"/></build></model>', '<!DOCTYPE model [<!ENTITY one "1">]><model><build><item objectid="&one;"/></build></model>',
            '<model><build><item objectid="4294967297"/></build></model>', '<model><build><item objectid="1"/></build></model>'.encode("utf-16"),
        ]
        seam = part("precise_seam_center")
        refused = [
            (bambu(seam), 1, "seam parts"), (bambu(part("precise_seam_center", old=True)), 1, "seam parts"), (bambu(part("new_part")), 1, "unknown type"),
            (bambu(seam), 0, "seam parts"), (bambu(seam), 3, "seam parts"), (bambu(seam, plates=""), 1, "seam parts"),
            (bambu(seam, plates=plate(1) + plate(2, 2)), 2, "seam parts"),  # on no plate: it can stand on any
            (prusa(kind("NegativeVolume")), 1, "negative parts"), (prusa(kind("ParameterModifier")), 1, "modifiers"),
            (prusa(kind("SupportBlocker")), 1, "support blockers"), (prusa(kind("SupportEnforcer")), 1, "support enforcers"),
            (prusa(kind("New")), 1, "unknown type"), (prusa('<metadata type="volume" key="modifier" value="1"/>'), 1, "modifiers"),
            ({"Metadata/model_settings.config": "<config>"}, 1, "Couldn't check"),
            ({**bambu(""), **{"metadata/model_settings.config": "<config/>"}}, 1, "two files"),
            # Odd forms that Bambu Studio still takes, or that it takes for solid.
            ({"Metadata\\model_settings.config": bambu(seam)["Metadata/model_settings.config"]}, 1, "seam parts"),
            ({"Metadata/model_settings.config": ('<?xml version="1.0" encoding="UTF-16"?>' + bambu(seam)["Metadata/model_settings.config"]).encode("utf-16")}, 1, "seam parts"),
            ({"Metadata/model_settings.config": f'<config><more><object id="01">{seam.replace("<part", "<volume")}</object></more>{plate(1, 1)}</config>'}, 1, "seam parts"),
            (bambu(part("ParameterModifier")), 1, "modifiers"), (bambu('<part id="1" lastid="5" subtype="modifier_part"/>'), 1, "modifiers"),
            ({**bambu(part("modifier_part")), **copies()}, 1, "modifiers"), ({**bambu(part("negative_part")), **copies("OrcaSlicer-2.5.5")}, 1, "negative parts"),
            # Ids that Bambu Studio reads as 0, and settings that it doesn't find.
            *(({"Metadata/model_settings.config": bambu(part("modifier_part"))["Metadata/model_settings.config"].replace(a, b, 1)}, 1, "modifiers") for a, b in
              [('<object id="1"', '<object id=" 1"'), ('<object id="1"', "<object"), ('<part id="1"', '<part id=" 1"'), ('<part id="1"', "<part")]),
            ({**bambu(part("modifier_part")), "3D/3dmodel.model": '<model><build><item objectid=" 1"/></build></model>'}, 1, "modifiers"),
            *(({**bambu(part(k)), "3D/3dmodel.model": copies(count=n)["3D/3dmodel.model"] + '<!--<build><item objectid="9"/>-->'}, 1, name)
              for k, n, name in (("precise_seam_center", 1, "seam parts"), ("modifier_part", 2, "modifiers"))),
            # Files made to hide that the object is printed, or that there are copies.
            *(({**bambu(seam), "3D/3dmodel.model": model}, 1, "seam parts") for model in hiding),
            *(({**bambu(part("modifier_part")), "3D/3dmodel.model": f'<model>{head}<resources/><build>{items}</build></model>'}, 1, "modifiers") for head, items in (
                ("", '<!-- objectid=\' --><item objectid="1"/><item objectid="&#49;"/>'), (f"<!--{own}-->", '<item objectid="1"/>' * 2), (own + own.replace("Bambu", "Other"), '<item objectid="1"/>' * 2),
                (own.replace("name=", "note=' name=\"Application\"' name=").replace('n">', 'n x">'), '<item objectid="1"/>' * 2))),
            ({**prusa(kind("NegativeVolume")), "3D/3dmodel.model": hiding[1]}, 1, "negative parts"),
            ({**bambu(seam), "3D/3dmodel.model": "<model/>", "3D/other.model": hiding[1], "_rels/.rels": rels("/3D/other.model")}, 1, "which model"),
            ({**bambu(seam), "3D/3dmodel.model": hiding[1], "_rels/.rels": rels("/3d/3DModel.model")}, 1, "seam parts"),
            *(({**bambu(seam), other: hiding[1], "3D/3dmodel.model": "<model/>"}, 1, "which model") for other in ("3d/3DModel.model", "3D\\3dmodel.model")),
            ({**bambu(part("modifier_part")), **copies(f"BambuStudio-02.09.02.65")} | {"3D/3dmodel.model": f'<model><?x {own}?><resources/><build>{"""<item objectid="1"/>""" * 2}</build></model>'}, 1, "modifiers"),
            # A plate that can't be read for sure: it could hold any object.
            *((bambu(seam, plates=bad + plate(2, 1)), 1, "seam parts") for bad in (
                plate(1, " 1"), plate(" 1", 1), plate(1, "4294967297"), plate(1, "0000000000001"), plate(1) .replace("</plate>", "<model_instance/></plate>"), plate(1, 1) + plate(1, 2))),
            (bambu(seam, plates=plate(0, 2) + plate(1, 2) + plate(2, 1)), 0, "seam parts"),
            ({"Metadata/model_settings.config": " " * (5 << 20) + "<config/>"}, 1, "too big"),
            ({"Metadata/model_settings.config": "<config>" + "<a>" * 5 + "</a>" * 5 + "</config>"}, 1, "check the model.s parts"),
            *(({place + "model_settings.config": "<config/>"}, 1, "wrong place") for place in ("./Metadata/", "/Metadata/", "")),
            ({**bambu(seam), "3D/other.model": copies()["3D/3dmodel.model"].replace('"1"', '"3"')}, 1, "seam parts"),  # not surely the one it prints
        ]
        for files, number, reason in refused:
            with self.subTest(files=files, plate=number), patch.object(server.subprocess, "run") as run, self.assertRaisesRegex(RuntimeError, reason):
                server.slice_3mf(zip_of({"Metadata/project_settings.config": "{}", **files}), number)
            run.assert_not_called()
        known = ("normal_part", "", "negative_part", "modifier_part", "support_blocker", "support_enforcer")
        for files, number in [(bambu(seam), 2), *((bambu(part(k)), 1) for k in known), (prusa(kind("ModelPart")), 1), (prusa(""), 1), ({}, 1),
                              ({**bambu(part("modifier_part")), **copies("BambuStudio-02.09.02.65")}, 1), ({**bambu(part("modifier_part")), **copies(count=1)}, 1),
                              ({**bambu(part("modifier_part")), **copies()}, 2), ({**bambu(""), **copies()}, 1),
                              # Not in the file, so nothing of it prints.
                              ({**bambu(seam), **copies(count=0)}, 1), ({**prusa(kind("NegativeVolume")), **copies(count=0)}, 1),
                              ({**bambu(seam), **copies(count=0), "_rels/.rels": rels("/3D/3dmodel.model")}, 1)]:
            with self.subTest(files=files, plate=number):
                server.check_parts(zip_of(files), number)

    def test_files_made_to_take_forever_are_soon_checked(self):
        many = 200_000
        start = time.monotonic()
        for tag in (b"<metadata name ", b"<item ", b"<item objectid ", b"<item objectid='1'/> "):
            self.assertLessEqual(len(server.split_copies(b"<model>" + tag * many, {1})), 1)
        for first, last in (('<object id="1">', "</object>"), ('<part id="1" subtype="modifier_part">', "</part>")):
            with self.assertRaisesRegex(RuntimeError, "Couldn't check"):
                server.check_parts(zip_of({"Metadata/model_settings.config": "<config>" + first * many + last * many + "</config>"}), 1)
        self.assertLess(time.monotonic() - start, 30)

    def test_a_file_with_very_many_ids_is_checked_without_keeping_them(self):
        model = b"<model>" + b"".join(b'<object id="%d"/><item objectid="%d"/>' % (i, i) for i in range(200_000))
        settings = '<config><object id="%d"><part id="1" subtype="modifier_part"/><part id="2" subtype="precise_seam_center"/></object></config>'
        data = [zip_of({"Metadata/model_settings.config": settings % i, "3D/3dmodel.model": model}) for i in (199_999, 200_000)]
        tracemalloc.start()
        try:
            with self.assertRaisesRegex(RuntimeError, "seam parts"):
                server.check_parts(data[0], 1)
            server.check_parts(data[1], 1)  # not in the file
            self.assertLess(tracemalloc.get_traced_memory()[1], 3 * len(model))
        finally:
            tracemalloc.stop()

    def test_a_file_that_lies_about_its_length_is_not_unpacked(self):
        real = 64 << 20
        settings = '<config><object id="1"><part id="1" subtype="precise_seam_center"/></object></config>'
        for name, files in (("Metadata/model_settings.config", {}), ("3D/3dmodel.model", {"Metadata/model_settings.config": settings})):
            made = io.BytesIO(zip_of(files))
            with zipfile.ZipFile(made, "a", zipfile.ZIP_DEFLATED) as z:
                z.writestr(name, b" " * real)
            data = made.getvalue().replace(real.to_bytes(4, "little"), (100).to_bytes(4, "little"))
            tracemalloc.start()
            try:
                with self.subTest(name=name), self.assertRaisesRegex(zipfile.BadZipFile, "CRC"):
                    server.check_parts(data, 1)
                self.assertLess(tracemalloc.get_traced_memory()[1], 4 << 20)
            finally:
                tracemalloc.stop()

    def test_successful_slice_preserves_pictures_summarises_and_cleans_workspace(self):
        source = zip_of({"Metadata/project_settings.config": "{}", "Metadata/plate_1.png": b"picture"})
        workspaces = []

        def studio(cmd, **kwargs):
            workspaces.append(kwargs["cwd"])
            out = cmd[cmd.index("--outputdir") + 1]
            with open(os.path.join(out, "sliced.gcode.3mf"), "wb") as f:
                f.write(zip_of({"Metadata/plate_1.gcode": gcode(START), "Metadata/slice_info.config": '<config><plate><metadata key="index" value="1"/><metadata key="prediction" value="42.5"/><metadata key="weight" value="3.2"/><filament id="1" type="PLA"/></plate></config>'}))
            with open(os.path.join(out, "result.json"), "w") as f:
                json.dump({"return_code": 0}, f)
            return Mock(returncode=0, stdout="", stderr="")

        with patch.object(server.subprocess, "run", side_effect=studio), patch.object(server, "conversion", return_value=(["--load-settings", "preset"], "old printer")):
            sliced, info = server.slice_3mf(source, 1, "new printer")
        self.assertEqual("old printer", info["converted_from"])
        self.assertEqual(42, info["plates"][0]["seconds"])
        self.assertEqual(3.2, info["plates"][0]["grams"])
        self.assertTrue(info["plates"][0]["has_picture"])
        self.assertEqual("PLA", info["plates"][0]["filaments"][0]["type"])
        with zipfile.ZipFile(io.BytesIO(sliced)) as z:
            self.assertEqual(b"picture", z.read("Metadata/plate_1.png"))
        self.assertTrue(all(not os.path.exists(w) for w in workspaces))

    def slice_with(self, stdout="", result=None, returncode=0, slices=True):
        """Slices with a stand-in for Bambu Studio that logs [stdout] and reports [result]; returns (info, its command)."""
        commands = []

        def studio(cmd, **kwargs):
            commands.append(cmd)
            out = cmd[cmd.index("--outputdir") + 1]
            if slices:
                with open(os.path.join(out, "sliced.gcode.3mf"), "wb") as f:
                    f.write(zip_of({"Metadata/plate_1.gcode": gcode(START)}))
            if result is not None:
                with open(os.path.join(out, "result.json"), "w") as f:
                    json.dump(result, f)
            return Mock(returncode=returncode, stdout=stdout, stderr="")

        with patch.object(server.subprocess, "run", side_effect=studio):
            _, info = server.slice_3mf(zip_of({"Metadata/project_settings.config": "{}"}), 1)
        return info, commands[0]

    # Real lines: Bambu Studio 02.08.02.61 and 02.09.02.65 (which adds the source position) with --debug 2.
    LOG = ("[2026-12-23 13:52:55.513807] [0x00007fc710316600] [warning] [BambuStudio.cpp:1917 run] cli mode, Current BambuStudio Version 02.09.02.65\n"
           "[2026-12-23 13:52:55.891569] [0x00007f8865090600] [warning] [BambuStudio.cpp:8177 run] plate 1: found NON_CRITICAL slicing warnings: "
           "It seems object floaty one has floating regions. Please re-orient the object or enable support generation.\n"
           "[2026-12-23 13:52:56.652949] [0x00007ffa8a2da540] [warning] plate 1: found NON_CRITICAL slicing warnings: "
           "It seems object fließ „zwei“ has floating regions. Please re-orient the object or enable support generation.\n")

    def test_every_warning_is_returned_once(self):
        last = "It seems object fließ „zwei“ has floating regions. Please re-orient the object or enable support generation."
        info, cmd = self.slice_with(self.LOG, {"return_code": 0, "sliced_plates": [{"id": 1, "warning_message": last}, "odd", {"warning_message": None}]})
        self.assertEqual([last, last.replace("fließ „zwei“", "floaty one")], info["warnings"])
        self.assertEqual("2", cmd[cmd.index("--debug") + 1])

    def test_a_plate_without_warnings_says_so(self):
        info, _ = self.slice_with(self.LOG.splitlines()[0], {"return_code": 0, "sliced_plates": [{"id": 1, "warning_message": ""}]})
        self.assertEqual([], info["warnings"])
        self.assertEqual([], server.slicer_warnings("", {"sliced_plates": None}))

    def test_a_flood_of_warnings_is_cut(self):
        found = server.slicer_warnings("\n".join(f"got warnings: {i} " + "x" * 900 for i in range(50)), {})
        self.assertEqual(server.MAX_WARNINGS, len(found))
        self.assertTrue(all(len(w) == server.MAX_WARNING_LENGTH for w in found))

    def test_made_up_log_lines_cannot_push_out_a_real_warning(self):
        real = "It seems object vase has floating regions."
        found = server.slicer_warnings("\n".join(f"got warnings: made up {i}" for i in range(50)), {"sliced_plates": [{"warning_message": real}]})
        self.assertEqual(real, found[0])
        self.assertEqual(server.MAX_WARNINGS, len(found))

    def test_the_result_header_stays_short_enough_for_home_assistant(self):
        info = {"plates": [{"index": 1}], "warnings": [f"{i}" + "ß" * 499 for i in range(20)]}
        header = server.result_header(info)
        self.assertLessEqual(len(header), server.MAX_RESULT_HEADER)
        self.assertEqual(info["warnings"][:2], json.loads(header)["warnings"])
        self.assertEqual([{"index": 1}], json.loads(header)["plates"])
        self.assertEqual(20, len(info["warnings"]))
        self.assertEqual({"plates": [], "warnings": ["a"]}, json.loads(server.result_header({"plates": [], "warnings": ["a"]})))

    def test_a_summary_that_is_too_long_without_its_warnings_is_shortened(self):
        plate = {"index": 1, "filaments": [{"id": "1", "type": "PLA"}]}
        settings = {"wall_loops": "3"}
        for info in ({"plates": [plate], "converted_from": "x" * 9000}, {"plates": [plate] * 400}):
            header = server.result_header({**info, "applied_settings": settings, "warnings": ["a"]})
            self.assertEqual({"plates": [plate], "applied_settings": settings, "warnings": ["a"]}, json.loads(header))
        self.assertEqual({"plates": [], "warnings": ["a"]}, json.loads(server.result_header({"plates": [{"printer": "x" * 9000}], "warnings": ["a"]})))
        # Almost too long: the warning matters more than where the project came from.
        nearly = {"plates": [plate], "converted_from": "x" * (server.MAX_RESULT_HEADER - 150), "warnings": ["w" * 400]}
        self.assertEqual({"plates": [plate], "warnings": ["w" * 400]}, json.loads(server.result_header(nearly)))

    def test_warnings_are_not_given_as_the_reason_for_a_failure(self):
        with self.assertRaises(RuntimeError) as e:
            self.slice_with(self.LOG + "Segmentation fault", returncode=139, slices=False)
        self.assertEqual("Bambu Studio couldn't slice it: ['Segmentation fault']", str(e.exception))

    def test_a_failure_with_only_warnings_in_the_log_shows_them(self):
        with self.assertRaises(RuntimeError) as e:
            self.slice_with(self.LOG, returncode=139, slices=False)
        self.assertIn("floaty one has floating regions", str(e.exception))

    def test_failed_slice_reports_studio_error_and_cleans_workspace(self):
        source = zip_of({"Metadata/project_settings.config": "{}"})
        workspaces = []

        def studio(cmd, **kwargs):
            workspaces.append(kwargs["cwd"])
            return Mock(returncode=1, stderr="bad geometry", stdout="")

        with patch.object(server.subprocess, "run", side_effect=studio):
            with self.assertRaisesRegex(RuntimeError, "bad geometry"):
                server.slice_3mf(source, 1)
        self.assertFalse(os.path.exists(workspaces[0]))

    def test_conversion_merges_a_machine_presets_inherited_parent(self):
        """Dual-nozzle printers (H2D) keep extruder_type and default_print_profile in a parent preset."""
        import tempfile
        with tempfile.TemporaryDirectory() as bbl:
            for folder in ("machine", "process", "filament"):
                os.makedirs(os.path.join(bbl, folder))
            def write(folder, name, body):
                with open(os.path.join(bbl, folder, f"{name}.json"), "w") as f:
                    json.dump(body, f)
            write("machine", "Dual 0.4", {"name": "Dual 0.4", "inherits": "dual_common", "include": ["Dual start"]})
            write("machine", "dual_common", {"default_print_profile": "0.20mm Standard @DUAL", "extruder_type": ["Direct Drive", "Direct Drive"]})
            write("machine", "Dual start", {"machine_start_gcode": "G28"})
            write("process", "0.20mm Standard @DUAL", {})
            project = zip_of({"Metadata/project_settings.config": json.dumps(
                {"printer_settings_id": "Other", "print_settings_id": "0.20mm Standard @Other", "filament_settings_id": []})})
            with patch.object(server, "BBL", bbl), patch.object(server, "PROFILES", os.path.join(bbl, "machine")), \
                    patch.object(server, "bare_filament", return_value="missing.json"):
                args, source = server.conversion(project, "Dual 0.4")
            with open(os.path.join(bbl, "machine", "pandy Dual 0.4.json")) as f:
                machine = json.load(f)
            with open(os.path.join(bbl, "process", "pandy process.json")) as f:
                process = json.load(f)
        self.assertEqual(["Direct Drive", "Direct Drive"], machine["extruder_type"])
        self.assertEqual("G28", machine["machine_start_gcode"])
        self.assertNotIn("inherits", machine)
        self.assertEqual("0.20mm Standard @DUAL", process["inherits"])
        self.assertEqual("Other", source)

    def test_summary_and_picture_fallbacks(self):
        self.assertEqual({"plates": [], "bambu": {"return_code": 1}}, server.summary(b"broken", {"return_code": 1, "secret": "omit"}))
        sliced = zip_of({"Metadata/plate_1.png": b"existing"})
        self.assertEqual(sliced, server.keep_pictures(zip_of({"Metadata/plate_1.png": b"source"}), sliced))
        with patch.object(server, "MAX_ENTRIES", 1), self.assertRaises(RuntimeError):
            server.check_zip(zip_of({"one": "a", "two": "b"}))


class RequestTest(unittest.TestCase):
    def handler(self, path="/slice", body=b"PKtest", headers=None):
        h = server.Handler.__new__(server.Handler)
        h.path = path
        h.client_address = (server.INGRESS_PROXY, 1)
        h.headers = {"Content-Length": str(len(body)), **(headers or {})}
        h.rfile = io.BytesIO(body)
        h.sent = []
        h._json = lambda status, data: h.sent.append((status, data))
        h._send = lambda *args: h.sent.append(args)
        return h

    def test_get_routes(self):
        with patch.object(server, "VERSION", "2.3.1.50", create=True):
            for path, status in (("/", 200), ("/health", 200), ("/missing", 404)):
                h = self.handler(path)
                h.do_GET()
                self.assertEqual(status, h.sent[0][0])
            self.assertIn(b"2.3.1.50", self.handler_response_root())

    def handler_response_root(self):
        h = self.handler("/")
        h.do_GET()
        return h.sent[0][1]

    def test_bad_requests_are_rejected_before_slicing(self):
        for path, body, headers, status in (
            ("/missing", b"PK", {}, 404),
            ("/slice?plate=x", b"PK", {}, 400),
            ("/slice", b"PK", {"Content-Length": "no"}, 400),
            ("/slice", b"", {}, 400),
            ("/slice", b"no zip", {}, 400),
        ):
            with self.subTest(path=path, headers=headers), patch.object(server, "slice_3mf") as slicer:
                h = self.handler(path, body, headers)
                h.do_POST()
                self.assertEqual(status, h.sent[0][0])
                slicer.assert_not_called()

    def test_busy_request_does_not_consume_body(self):
        with patch.object(server, "LOCK") as lock:
            lock.acquire.return_value = False
            h = self.handler()
            h.do_POST()
            self.assertEqual(503, h.sent[0][0])
            self.assertEqual(b"PKtest", h.rfile.read())
            lock.release.assert_not_called()

    def test_slice_errors_release_lock_and_map_to_http_status(self):
        for error, status in ((subprocess.TimeoutExpired("studio", 1), 504), (RuntimeError("unsafe"), 422), (zipfile.BadZipFile(), 422), (KeyError("settings"), 422)):
            with self.subTest(error=error), patch.object(server, "slice_3mf", side_effect=error), patch.object(server, "LOCK") as lock:
                h = self.handler()
                h.do_POST()
                self.assertEqual(status, h.sent[0][0])
                lock.release.assert_called_once()

    def test_download_returns_binary_and_metadata(self):
        with patch.object(server, "slice_3mf", return_value=(b"sliced", {"plates": []})) as slicer:
            h = self.handler("/slice?plate=2&printer=X1C&bed_type=hot_plate&name=Cube.3mf")
            h.do_POST()
            slicer.assert_called_once_with(b"PKtest", 2, "X1C", "hot_plate", "", "")
            self.assertEqual((200, b"sliced", "application/octet-stream"), h.sent[0][:3])
            self.assertIn("Cube.gcode.3mf", h.sent[0][3]["Content-Disposition"])
            self.assertEqual({"plates": []}, json.loads(h.sent[0][3]["X-Pandy-Result"]))

    def test_upload_headers_success_and_failure(self):
        with patch.object(server, "slice_3mf", return_value=(b"sliced", {"plates": []})):
            h = self.handler("/slice?upload=1")
            h.do_POST()
            self.assertEqual(400, h.sent[0][0])
            headers = {"X-Printer-Ip": "192.0.2.1", "X-Printer-Serial": "serial", "X-Printer-Code": "code"}
            with patch.object(server, "upload", return_value="cache/model.gcode.3mf") as upload:
                h = self.handler("/slice?upload=1", headers=headers)
                h.do_POST()
                self.assertEqual(200, h.sent[0][0])
                self.assertEqual(6, h.sent[0][1]["size"])
                upload.assert_called_once_with("192.0.2.1", "serial", "code", "model.gcode.3mf", b"sliced")
            with patch.object(server, "upload", side_effect=OSError("offline")):
                h = self.handler("/slice?upload=1", headers=headers)
                h.do_POST()
                self.assertEqual(424, h.sent[0][0])
                self.assertIn("offline", h.sent[0][1]["error"])

    def test_upload_checks_certificate_before_sending_credentials(self):
        with patch.object(server, "ImplicitFtps") as ftps:
            ftp = ftps.return_value
            ftp.sock.getpeercert.return_value = {"subject": ((("commonName", "SERIAL"),),)}
            self.assertEqual("cache/model.gcode.3mf", server.upload("192.0.2.1", "serial", "code", "model.gcode.3mf", b"data"))
            ftp.login.assert_called_once_with("bblp", "code")
            self.assertEqual("STOR /cache/model.gcode.3mf", ftp.storbinary.call_args.args[0])
            ftp.quit.assert_called_once()
            ftp.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "not OTHER"):
                server.upload("192.0.2.1", "OTHER", "code", "model.gcode.3mf", b"data")
            ftp.login.assert_not_called()
