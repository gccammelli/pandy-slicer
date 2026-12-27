"""The collision check for objects printed one after another (pandy_slicer/sequence.py), against real sliced files.

tests/sequence/<engine>/ holds plates sliced by Bambu Studio 2.8 and OrcaSlicer 2.5.0 with the plates' manifest,
made by the Pandy app's tools/sequence_fixtures.py (--engine bambu|orca) and shared with its tests: every plate an
engine sliced passes, but for the ones Pandy is stricter on, and each made unsafe one way at a time is refused.
"""
import gzip
import importlib.util
import io
import json
import math
import os
import random
import re
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sequence", os.path.join(HERE, "..", "pandy_slicer", "sequence.py"))
sequence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sequence)

ENGINES = {
    # Plates the engine slices that the check refuses: brims are left out of the engines' own checks, the X1's
    # first-layer scan between objects is the printer's own, and Orca's narrower rod band on the A1s.
    "bambu": {"X1C-brim-close", "X1C-first-layer-scan"},
    "orca": {"X1C-brim-close", "X1C-first-layer-scan", "A1-rod-band", "A1M-rod-band"},
}

HEADER = ("; CONFIG_BLOCK_START\n; printer_model = Bambu Lab X1 Carbon\n; printable_area = 0x0,256x0,256x256,0x256\n"
          "; print_sequence = by object\n; CONFIG_BLOCK_END\nG28\nG29\nG90\nM83\nG1 Z5\nG1 X128 Y-2\nG1 Z0.3\nG1 X200 E10\nG1 Z2\n")


def column(x=20, y=20, height=20.0, label=1):
    """A thin column of print, then the label closed: the head at its top."""
    layers = "".join(f"G1 Z{k * 0.2:.1f}\nG1 X{x + 0.5} Y{y} E0.1\nG1 X{x} Y{y} E0.1\n" for k in range(1, round(height / 0.2) + 1))
    return f"; start printing object, unique label id: {label}\nG1 Z0.2\nG1 X{x} Y{y}\n" + layers + \
        f"; stop printing object, unique label id: {label}\n"


class FixtureTest(unittest.TestCase):
    def plates(self, engine):
        folder = os.path.join(HERE, "sequence", engine)
        with open(os.path.join(folder, "manifest.json")) as f:
            manifest = json.load(f)
        for name, e in sorted(manifest.items()):
            if e["result"] == "accepted":
                yield name, e, gzip.open(os.path.join(folder, e["gcode"])).read().decode()

    def test_every_engine_has_plates(self):
        for engine in ENGINES:
            names = [n for n, _, _ in self.plates(engine)]
            self.assertGreater(len(names), 20, engine)
            for printer in ("X1C", "P1S", "A1", "A1M", "P2S", "H2D"):
                self.assertIn(f"{printer}-by-object", names, engine)

    def test_sliced_plates_pass_and_the_stricter_ones_do_not(self):
        for engine, stricter in ENGINES.items():
            for name, e, g in self.plates(engine):
                with self.subTest(engine=engine, plate=name):
                    p = sequence.problems(g)
                    self.assertEqual(name in stricter, bool(p), p)

    def test_unsafe_changes_are_refused(self):
        for engine, stricter in ENGINES.items():
            for name, e, g in self.plates(engine):
                if e["print_sequence"] != "by object" or name in stricter:
                    continue
                lines = g.split("\n")
                starts = [i for i, l in enumerate(lines) if l.startswith("; start printing object")]
                first = lines[starts[0]]
                if all(lines[i] == first for i in starts):
                    continue  # one object only
                second = next(i for i in starts if lines[i] != first)
                at = next(i for i in range(second, len(lines)) if lines[i].startswith("G1 X") and " E" in lines[i]) + 1
                for insert in ("G28", "G29", "T2", "M9999", "M976 S1 P1"):
                    with self.subTest(engine=engine, plate=name, insert=insert):
                        self.assertTrue(sequence.problems("\n".join(lines[:at] + [insert] + lines[at:])))
                # Travelling between the first object and the next at 1 mm instead of above it.
                stop = max(i for i, l in enumerate(lines[:second]) if l.startswith("; stop printing object"))
                low = lines[:]
                for i in range(stop, second):
                    low[i] = re.sub(r"Z[0-9.]+", "Z1", low[i])
                with self.subTest(engine=engine, plate=name, change="low travel"):
                    self.assertTrue(sequence.problems("\n".join(low)))


class RulesTest(unittest.TestCase):
    def test_far_apart_passes_and_close_is_refused(self):
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z21\nG1 X200 Y20\nG1 Z0.2\nG1 X201 Y20 E1\n"))
        p = sequence.problems(HEADER + column() + "G1 Z21\nG1 X60 Y20\nG1 Z0.2\nG1 X61 Y20 E1\n")
        self.assertTrue(p and "the toolhead, 68 mm round the nozzle" in p[0], p)

    def test_rod_lid_and_nozzle(self):
        tall = column(height=40)
        self.assertIn("gantry rod", sequence.problems(HEADER + tall + "G1 Z41\nG1 X200 Y20\nG1 Z1\n")[0])
        self.assertEqual([], sequence.problems(HEADER + tall + "G1 Z41\nG1 X200 Y200\nG1 Z1\n"))
        self.assertTrue(any("is lower than" in p for p in sequence.problems(HEADER + column(height=95) + "G1 Z96\nG1 X200 Y200\nG1 Z1\n")))
        low = column(height=3)
        self.assertIn("the nozzle, at Z 0.2 mm", sequence.problems(HEADER + low + "G1 Z4\nG1 X22.5 Y20\nG1 Z0.2\n")[0])
        self.assertEqual([], sequence.problems(HEADER + low + "G1 Z4\nG1 X30 Y20\nG1 Z0.2\n"))

    def test_commands_and_positions(self):
        base = HEADER + column() + "G1 Z21\nG1 X200 Y200\nG1 Z10\n"
        for cmd, text in (("G28", "G28 drives the nozzle down"), ("T1", "T1 may move"), ("M9999 S1", "M9999 may move"),
                          ("M976 S1 P1", "first-layer scan"), ("M620.1 X10 Y20", "M620.1"), ("G20", "inches"),
                          ("G2 X10 Y10 R1", "G2 may move")):
            with self.subTest(cmd=cmd):
                self.assertTrue(any(text in p for p in sequence.problems(base + cmd + "\n")), sequence.problems(base + cmd + "\n"))
        for cmd in ("M400", "M106 P2 S255", "M620.1 E F523 T240", "M1002 judge_flag x", "G4 P100", "M73 P50"):
            self.assertEqual([], sequence.problems(base + cmd + "\n"), cmd)
        # An unknown command loses the position: coming down again before naming X, Y and Z is refused.
        self.assertIn("position is not known", sequence.problems(HEADER + column() + "G1 Z25\nM9999\nG1 X100\nG1 Z1\n")[0])
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z25\nM9999\nG1 Z26\nG1 X200 Y200 Z30\n"))
        # G92, relative moves, G00/G01, lowercase, CRLF.
        self.assertIn("G92 moves the coordinates", sequence.problems(HEADER + column() + "G1 Z25\nG92 X0 Y0 Z0\nG1 X40 Y0 Z1\n")[0])
        self.assertIn("the toolhead", sequence.problems(HEADER + column() + "G91\nG1 X40\nG1 Z-19\nG90\n")[0])
        self.assertIn("the toolhead", sequence.problems((HEADER + column() + "g01 z25\ng00 x60 y20\ng1 z1\n").replace("\n", "\r\n"))[0])
        # Arcs: a full circle passing the column at a low height; a G18 arc.
        self.assertTrue(sequence.problems(HEADER + column() + "G1 Z25\nG1 X100 Y20\nG1 Z1\nG3 X100 Y20 I-40 J0\n"))
        self.assertTrue(any("XY plane" in p for p in sequence.problems(HEADER + column() + "G18\nG2 X40 Z5 I10 K0\n")))

    def test_start_sequence_and_files_without_markers(self):
        # A tall purge in the start sequence counts; a low one does not.
        purge = "".join(f"G1 Z{k * 0.2:.1f}\nG1 X51 Y50 E0.5\nG1 X50 Y50 E0.5\n" for k in range(1, 31))
        start = HEADER.replace("G1 Z2\n", "G1 X50 Y50 Z0.2\n" + purge + "G1 Z7\nG1 X60 Y60\n")
        self.assertIn("the purge line", sequence.problems(start + "; CHANGE_LAYER\nG1 Z0.2\nG1 X61 Y60 E1\n")[0])
        self.assertEqual([], sequence.problems(HEADER + "; CHANGE_LAYER\nG1 Z0.2\nG1 X130 Y0.5 E1\n"))
        # No labels or layer markers: checked from the top.
        bare = "G28\nG90\nM83\nG1 Z0.2\nG1 X20 Y20\n" + "".join(f"G1 Z{k * 0.2:.1f}\nG1 X20.5 Y20 E0.1\n" for k in range(1, 101)) + "G1 Z25\nG1 X80 Y20\nG1 Z0.2\n"
        self.assertIn("the toolhead", sequence.problems(bare)[0])

    def test_clearance_is_never_less_safe_than_the_table(self):
        x1 = sequence.KNOWN["Bambu Lab X1 Carbon"]
        self.assertEqual(x1, sequence.clearance({"printer_model": "Bambu Lab X1 Carbon", "extruder_clearance_max_radius": "10", "nozzle_height": "40"}))
        self.assertEqual(80, sequence.clearance({"printer_model": "Bambu Lab X1 Carbon", "extruder_clearance_max_radius": "80,70"})[0])
        self.assertEqual(sequence.CAUTIOUS, sequence.clearance({"printer_model": "Some Printer", "nozzle_height": "x"}))
        self.assertEqual("Bambu Lab X1 Carbon", sequence.printer_model({"inherits_group": '"a";"Bambu Lab X1 Carbon 0.4 nozzle"'}))
        self.assertIsNone(sequence.printer_model({"inherits_group": '"Mine 0.4 nozzle"'}))
        self.assertEqual((-1e9, -1e9, 1e9, 1e9), sequence.printable_area({"printable_area": "0x0,1x"}))
        for area in ("NaNx0,256x0,256x256,0x256", "0x0,infx0,256x256,0x256", "0x0,256x0,256x256,0x256,oops", "0x0,256x0"):
            self.assertEqual((-1e9, -1e9, 1e9, 1e9), sequence.printable_area({"printable_area": area}), area)
        self.assertEqual((0, 0, 256, 256), sequence.printable_area({"printable_area": "0x0,256x0,256x256,0x256"}))
        self.assertEqual(["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st"], [sequence.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21)])
        self.assertEqual("12.3 mm", sequence.mm(12.34))

    def test_random_plates_against_brute_force(self):
        """Random boxes printed by object (walls only, travelling above the tallest so far): when every pair is apart
        by the reach and the heights are within the limits, the file passes; when a pair is closer than the reach
        less the allowance, it is refused."""
        r = random.Random(144)
        reach, rod, lid, dist_rod, nozzle_h, _ = sequence.KNOWN["Bambu Lab X1 Carbon"]
        passed = refused = 0
        for _ in range(200):
            boxes = []
            for _ in range(r.randint(2, 4)):
                x, y, s = r.uniform(10, 230), r.uniform(10, 230), r.uniform(4, 15)
                boxes.append((x, y, s, r.choice([r.uniform(1, 30), r.uniform(5, 33)])))
            g, done = [HEADER], 0.0
            for k, (x, y, s, h) in enumerate(boxes):
                if k:
                    g.append(f"G1 Z{done + 0.4:.3f}\n")
                g.append(f"G1 X{x + s / 2:.3f} Y{y + s / 2:.3f}\n")
                z = 0.2
                while True:
                    g.append(f"; CHANGE_LAYER\n; start printing object, unique label id: {k}\nG1 Z{z:.3f}\nG1 X{x:.3f} Y{y:.3f}\n")
                    for px, py in ((x + s, y), (x + s, y + s), (x, y + s), (x, y)):
                        g.append(f"G1 X{px:.3f} Y{py:.3f} E0.5\n")
                    g.append(f"; stop printing object, unique label id: {k}\n")
                    if z >= h - 1e-9:
                        break
                    z = min(h, z + 2)
                done = max(done, h)

            def gap(a, b):
                dx = max(0, b[0] - (a[0] + a[2]), a[0] - (b[0] + b[2]))
                dy = max(0, b[1] - (a[1] + a[2]), a[1] - (b[1] + b[2]))
                return math.hypot(dx, dy), dy
            pairs = [(i, j) for j in range(len(boxes)) for i in range(j)]
            p = sequence.problems("".join(g))
            safe = all(gap(boxes[i], boxes[j])[0] >= reach - 0.2 for i, j in pairs) and \
                all(boxes[i][3] <= rod or gap(boxes[i], boxes[j])[1] >= dist_rod for i, j in pairs)
            clash = any(gap(boxes[i], boxes[j])[0] < reach - sequence.SLACK - 0.05 and boxes[i][3] > 0.2 + nozzle_h for i, j in pairs)
            if safe:
                passed += 1
                self.assertEqual([], p, boxes)
            if clash:
                refused += 1
                self.assertTrue(p, boxes)
        self.assertGreater(passed, 5)
        self.assertGreater(refused, 50)


class CornersTest(unittest.TestCase):
    def test_geometry_corners(self):
        self.assertFalse(sequence.inside((0, 0), [(0, 0), (1, 1)]))
        self.assertEqual(math.inf, sequence.segment_hull((0, 0), (1, 1), []))
        self.assertEqual([(0, 0), (1, 1)], sequence.densify([(0, 0), (1, 1)]))
        self.assertEqual(3, len(sequence.densify([(0, 0), (1, 1), (2, 2)])))

    def test_many_problems_stop_at_five(self):
        g = HEADER + "".join(column(x=10 + 25 * k, height=10, label=k) + "G1 Z11\n" for k in range(8))
        self.assertEqual(sequence.MAX_PROBLEMS, len(sequence.problems(g)))

    def test_absolute_extrusion_homing_y_and_radius_arcs(self):
        # M82: extrusion is E growing; a column printed so, then the toolhead comes down beside it.
        col = "; start printing object, unique label id: 1\nM82\nG92 E0\nG1 X20 Y20 Z0.2\n" + \
            "".join(f"G1 Z{k * 0.2:.1f}\nG1 X20.5 Y20 E{k}\n" for k in range(1, 101)) + "; stop printing object, unique label id: 1\n"
        self.assertIn("the toolhead", sequence.problems(HEADER + col + "G1 Z21\nG1 X60 Y20\nG1 Z1\n")[0])
        self.assertIn("position is not known", sequence.problems(HEADER + column() + "G1 Z25\nG28 Y\nG1 Z5\n")[0])
        # A radius arc printing a half ring: material along the arc, not only its ends.
        half = "; start printing object, unique label id: 1\nG1 X110 Y100 Z0.2\n" + \
            "".join(f"G1 Z{k * 0.2:.1f}\nG1 X110 Y100\nG2 X90 Y100 R10 E2\n" for k in range(1, 76)) + "; stop printing object, unique label id: 1\n"
        self.assertTrue(any("the nozzle, at Z" in p for p in sequence.problems(HEADER + half + "G1 Z16\nG1 X100 Y88\nG1 Z1\n")))
        self.assertFalse(any("the nozzle, at Z" in p for p in sequence.problems(HEADER + half + "G1 Z16\nG1 X100 Y112\nG1 Z1\n")))


class ReviewFixesTest(unittest.TestCase):
    def test_g92_after_printing_is_refused(self):
        p = sequence.problems(HEADER + column() + "G1 Z25\nG92 Z100\nG1 Z76\n")
        self.assertTrue(any("G92 moves the coordinates" in x for x in p), p)
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z25\nG92 E0\n"))
        self.assertEqual([], sequence.problems(HEADER + "G92 X0 Y0 Z0\n; CHANGE_LAYER\nG1 X100 Y100 Z0.2\nG1 X101 Y100 E1\n"))

    def test_blocks_the_printer_may_skip(self):
        g = HEADER + column() + "G1 Z25\nG1 X200 Y200\nM622 J1\nG1 Z26\nG1 X65 Y245\nG1 Y265\nM623\n"
        self.assertIn("position is not known", sequence.problems(g + "G1 Z1\n")[0])
        self.assertEqual([], sequence.problems(g + "G1 X200 Y200 Z25\nG1 Z1\n"))
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z25\nG1 X200 Y200\nM622 J1\nM971 S11\nM623\nG1 Z1\n"))
        nested = HEADER + column() + "G1 Z25\nG1 X200 Y200\nM622 J1\nM622 J0\nG1 X210\nM623\nM623\nM623\nG1 Z1\n"
        self.assertIn("position is not known", sequence.problems(nested)[0])

    def test_a_block_that_only_lifts(self):
        # Only Z moved inside the block: X and Y stay known, Z is the lower of before and after.
        g = HEADER + column() + "G1 Z25\nG1 X200 Y200\nM622 J1\nG1 Z30\nM623\n"
        self.assertEqual([], sequence.problems(g + "G1 Z26\nG1 X210 Y200\n"))
        # Above the print either way, so moving across is fine; coming down beside the column is not.
        self.assertEqual([], sequence.problems(g + "G1 X60 Y20\n"))
        self.assertTrue(sequence.problems(g + "G1 X60 Y20\nG1 Z1\n"))
        # An arc in another plane before anything is printed: only the head's place is lost.
        self.assertEqual([], sequence.problems(HEADER + "G18\nG2 X60 Z5 I5 K0\nG17\nG1 X10 Y10 Z5\n"))

    def test_orcas_reach_key(self):
        self.assertEqual(90, sequence.clearance({"printer_model": "Bambu Lab X1 Carbon", "extruder_clearance_radius": "90"})[0])
        self.assertEqual(68, sequence.clearance({"printer_model": "Bambu Lab X1 Carbon", "extruder_clearance_radius": "57",
                                                 "extruder_clearance_max_radius": "68"})[0])


class SecondReviewTest(unittest.TestCase):
    def test_line_numbers_and_checksums(self):
        self.assertIn("the toolhead", sequence.problems(HEADER + column() + "N10 G1 Z25*11\nN11 G1 X60 Y20*90\nN12 G1 Z1*3\n")[0])
        self.assertEqual([], sequence.problems(HEADER + column() + "N10 G1 Z25*11\nN11 G1 X200 Y200*90\nN12 G1 Z1*3\nN13\n"))

    def test_tool_changes_lose_the_heads_place(self):
        self.assertIn("position is not known", sequence.problems(HEADER + column() + "G1 Z25\nG1 X200 Y200\nT1\nG1 Z1\n")[0])
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z25\nG1 X200 Y200\nT1\nG1 X200 Y200\nG1 Z1\n"))
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z25\nG1 X200 Y200\nM620.1 E F300\nG1 Z1\n"))

    def test_arcs_in_other_planes_and_bad_turns(self):
        g = HEADER + "; CHANGE_LAYER\nG1 X50 Y50 Z0.2\nG1 X51 Y50 E1\nG18\nG2 X60 Z0.2 I5 K0\n"
        self.assertTrue(any("XY plane" in p for p in sequence.problems(g)))
        self.assertEqual([], sequence.problems(HEADER + column() + "G1 Z21\nG1 X200 Y200\nG2 X210 Y200 I5 J0\n"))
        self.assertIn("not written as slicers write it", sequence.problems(HEADER + column() + "G1 Z21\nG1 X200 Y200\nG2 X210 Y200 I5 J0 P\n")[0])

    def test_rod_band_is_the_wider_of_both_engines(self):
        # X1: Bambu Studio 33 mm, OrcaSlicer 34 (half the reach); 30.5 mm away in Y is refused (34 - 3 allowance).
        tall = column(height=40)
        self.assertIn("gantry rod", sequence.problems(HEADER + tall + "G1 Z41\nG1 X200 Y50.5\nG1 Z1\n")[0])
        self.assertEqual([], sequence.problems(HEADER + tall + "G1 Z41\nG1 X200 Y51.5\nG1 Z1\n"))


class CodeRabbitTest(unittest.TestCase):
    def test_checksum_on_the_command_word(self):
        self.assertTrue(any("G28 drives the nozzle down" in p for p in sequence.problems(HEADER + column() + "G1 Z25\nN20 G28*33\n")))

    def test_homing_after_one_first_layer(self):
        g = HEADER + "; start printing object, unique label id: 1\nG1 X50 Y50 Z0.2\nG1 X60 Y50 E1\n; stop printing object, unique label id: 1\nG28\n"
        self.assertTrue(any("G28 drives the nozzle down" in p for p in sequence.problems(g)))

    def test_low_purge_lines_stay_out_beside_a_tall_deposit(self):
        tall = "G1 X230 Y230 Z0.2\n" + "".join(f"G1 Z{k * 0.2:.1f}\nG1 X231 Y230 E0.5\n" for k in range(1, 16))
        start = HEADER.replace("G1 Z2\n", tall + "G1 X20 Y5 Z0.3\nG1 X100 Y5 E3\nG1 Z2\n")
        self.assertEqual([], sequence.problems(start + "; CHANGE_LAYER\nG1 X60 Y6 Z0.2\nG1 X61 Y6 E1\n"))

    def test_relative_e_carries_the_extruder_on(self):
        # E1 off the plate, then M82: a move to E1 on the plate is a travel (homing then is fine), to E2 an extrusion.
        start = HEADER + "; CHANGE_LAYER\nG92 E0\nM83\nG1 X10 Y-5 Z5\nG1 X12 Y-5 E1\nM82\n"
        self.assertEqual([], sequence.problems(start + "G1 X50 Y50 E1\nG28\n"))
        self.assertTrue(any("G28 drives" in p for p in sequence.problems(start + "G1 X50 Y50 E2\nG28\n")))

    def test_e_inside_a_block_the_printer_may_skip(self):
        skipped = HEADER + "; CHANGE_LAYER\nG92 E0\nM82\nG1 X10 Y-5 Z5\nM622 J1\nG1 E5\nM623\n"
        self.assertTrue(any("G28" in p for p in sequence.problems(skipped + "G1 X50 Y50 E3\nG28\n")))
        self.assertEqual([], sequence.problems(skipped + "G92 E0\nG1 X50 Y50 E0\nG28\n"))
        reset = HEADER + "; CHANGE_LAYER\nM82\nG1 X10 Y-5 Z5\nM622 J1\nG92 E0\nM623\n"
        self.assertTrue(any("G28" in p for p in sequence.problems(reset + "G1 X50 Y50 E0\nG28\n")))

    def test_blocks_that_change_modes(self):
        base = HEADER + column() + "G1 Z21\nG1 X200 Y200\n"
        self.assertTrue(any("coordinate modes" in p for p in sequence.problems(base + "M622 J1\nG91\nM623\n")))
        self.assertEqual([], sequence.problems(base + "M622 J1\nG91\nG1 Z1\nG90\nM623\nG1 X200 Y200 Z22\n"))


class NewestRulesTest(unittest.TestCase):
    """The rules added to Pandy's SequenceGcode.kt since the first version here, with the cases of its tests."""

    def header(self, model="Bambu Lab X1 Carbon", *settings):
        return HEADER.replace("Bambu Lab X1 Carbon", model).replace("; print_sequence", "".join(f"; {s}\n" for s in settings) + "; print_sequence")

    def finished(self, model="Bambu Lab X1 Carbon", *settings):
        return self.header(model, *settings) + "; CHANGE_LAYER\n" + column() + "G90\nG1 Z20.4 F900\n"

    def refused(self, g, text):
        p = sequence.problems(g)
        self.assertTrue(any(text in x for x in p), f"{text}: {p}")

    def passes(self, g):
        self.assertEqual([], sequence.problems(g))

    def test_the_p3cs_end_code(self):
        away = "G380 S2 Z{} F900 P15000\n".format
        p3c = self.finished("Bambu Lab P3C")
        self.passes(p3c + away(30) + "G1 X100 Y200\n" + away(155))
        bed = "G380 drives the nozzle down to the bed"
        for g in (away(60) + away(30), away("19.99"), "G91\n" + away(30), "M622 J1\n" + away(30) + "M623\n", "G380 S2 Z30 F1200\n",
                  "M622 J1\nG1 Z100\nM623\n" + away(30), "G380 S2 Z3e1 F900 P15000\n"):
            with self.subTest(g=g):
                self.refused(p3c + g, bed)
        self.refused(self.finished() + away(30), bed)
        self.refused(p3c + away(60) + "G1 X80 Y20 E2\n", "from a height Pandy does not know")
        self.passes(p3c + away(60) + "G1 Z25\nG1 X80 Y20 E2\n")
        self.assertEqual("Bambu Lab P3C", sequence.printer_model({"inherits_group": '"a";"Bambu Lab P3C 0.4 nozzle"'}))

    def test_nested_blocks_may_each_be_skipped(self):
        base = self.finished() + "G1 X150 Y150\n"
        self.refused(base + "M622 J1\nG1 Z5\nM622 J1\nG1 Z50\nM623\nM623\nG1 X20 Y20\n", "Z 5 mm")
        self.refused(base + "M622 J1\nM622 J1\nG91\nM623\nG90\nM623\n", "coordinate modes")
        self.refused(base + "M622 J1\nG1 X160\nM622 J1\nM400\nM623\nM623\nG1 Z5\n", "position is not known")
        self.passes(base + "M622 J1\nG1 Z25\nM622 J1\nG1 Z50\nM623\nM623\nG1 X20 Y20\n")

    def test_a_smooth_timelapse_without_a_hop(self):
        # OrcaSlicer 2.5.4, P1S: only the block the printer may skip climbs to the next layer.
        def lapse(z):
            return f"; CHANGE_LAYER\nM1002 judge_flag timelapse_record_flag\nM622 J1\nG1 X65 Y245 F20000\nG17\nG2 Z{z} I0.86 J0.86 P1\nG1 Y265\nG1 X100\nG1 Y255\nM623\n"
        tower = "G1 X21 Y224.5 F30000\nG1 E.8 F1800\nG1 X21.5 Y224.5\nG3 X19.5 Y224.7 I-1 J-0.5 E0.09\n"
        for hop in ("z_hop = 0", "z_hop = 0.4", "z_hop = 5"):
            start = self.header("Bambu Lab P1S", "timelapse_type = 1", hop) + "G1 Z0.2\n" + lapse("0.2") + tower
            self.passes(start)
            self.refused(start + lapse("0.4") + tower, "Slice again with the traditional time-lapse")
            self.passes(start + lapse("0.4") + "G1 Z0.4\n" + tower)
        # A block that ends a hop: as far down as the file's own hop.
        for settings, high, too_high in ((("z_hop = 0.4,0.4",), 20.4, 20.6), (("z_hop = 50",), 25, 25.2), (("z_hop = 0.4", "filament_z_hop = 1.2,nil"), 21.2, 21.4),
                                         (("z_hop = 5", "filament_z_hop = 0"), 20, 20.2), (("z_hop = nil", "filament_z_hop = -1,nan,inf"), 20, 20.2), ((), 20, 20.2)):
            for z, text in ((high, None), (too_high, "the printer may skip")):
                g = self.finished("Bambu Lab P1S", *settings) + f"G1 X150 Y150\nG1 Z{z}\nM622 J1\nG1 Z20\nM623\nG1 X121 Y224.5\nG1 X122 Y224.5 E0.1\n"
                with self.subTest(settings=settings, z=z):
                    self.refused(g, text) if text else self.passes(g)

    def test_unknown_heights_places_and_modes(self):
        start = self.header().replace("G1 Z2\n", "G1 Z2\nG28\n")
        self.refused(start + "; CHANGE_LAYER\nG1 X20 Y20 E1\n", "from a height Pandy does not know")
        self.passes(start + "; CHANGE_LAYER\nG1 X20 Y20 Z0.2\nG1 X30 Y20 E1\n")
        self.refused(self.finished() + "G28 X\nG91\nG1 X5 E1\nG90\n", "at a place Pandy does not know")
        self.refused(self.header() + "M622 J1\nG91\nM623\n; CHANGE_LAYER\nG1 X20 Y20 Z0.2\n", "coordinate modes")
        self.passes(self.header() + "M622 J1\nG91\nM623\nG90\n; CHANGE_LAYER\nG1 X20 Y20 Z0.2\n")
        arc = self.header() + "; CHANGE_LAYER\nG1 X60 Y60 Z0.2\nG18\nG2 X100 Y60 Z30 I20 K0{}\nG17\n"
        self.refused(arc.format("") + "G1 X101 Y60 E1\n", "from a height Pandy does not know")
        self.refused(arc.format(" E3"), "lays material along an arc")
        # A block that moved in Z doesn't hide the line laid after it: at 8 mm across the middle of one at 10 mm.
        line = self.header("Bambu Lab X1 Carbon", "z_hop = 0.4") + "; CHANGE_LAYER\nG1 X20 Y60 Z10\nM622 J1\nG1 Z10.4\nG1 Z10\nM623\nG1 X150 Y60 E9\nG1 Z30\nG1 X40 Y150\nG1 X85\n"
        self.refused(line + "G1 Z8\nG1 Y30\n", "the nozzle, at Z 8 mm")

    def test_offsets_probing_and_odd_forms(self):
        base = self.finished()
        for g in ("G10 L2 P1 Z-20", "G29.1 Z-0.5", "M206 X50", "M290 Z-1", "G52 Z-5", "G53 G1 Z0"):
            self.refused(base + g + "\n", "moves the coordinates once the print has begun")
        for g in ("G38 Z0", "G38.2 Z0", "G38.5 Z0"):
            self.refused(base + g + "\n", "drives the nozzle down to the bed")
        for g in ("G1Z0", "G1 X20 Y20Z0", "G1 Z3e1", "G1 Z--5", "N5G1 Z0", "G1 Z0 Z25", "G1 X10 x20", "G1 Z", "G92 E", "G1 X10,Z0", "G1. X10", "G1 X1.2.3", "G1 X.",
                  "G1 X\u0661", "M206 Z-20X0", "M620.1 E0X10Y20", "T1Z0", "G1 X" + "1" * 100_000 + "Z0"):
            self.refused(base + g + "\n", "is not written as slicers write it")
        for g in ("G1 X100. Y+20 Z30.5", "G1 E-.8 F1800", "N5 G1 X100 Y20 Z30*71", "G28 X", "G10", "G29.1", "M620.1 E F523.843 T2", "M117 G1Z0", "G150.3"):
            self.passes(base + g + "\n")
        self.refused(self.header() + "; CHANGE_LAYER\nG92 Z0\n", "G92 moves the coordinates once the print has begun")
        # In the start sequence an odd line isn't refused, but it loses the head's place and height.
        self.refused(self.header() + "G1Z0\n; CHANGE_LAYER\nG1 X20 Y20 E1\n", "from a height Pandy does not know")
        self.passes(self.header() + "G1Z0\n; CHANGE_LAYER\nG1 X20 Y20 Z0.2\nG1 X30 Y20 E1\n")

    def test_the_scrape_of_the_prime_tower(self):
        layers = "".join(f"; CHANGE_LAYER\nG1 Z{k * 0.2:.1f}\nG1 X17 Y220\nG1 X25.9 Y220 E1\nG1 X25.9 Y240 E1\nG1 X17 Y240 E1\nG1 X17 Y220 E1\n" for k in range(1, 51))

        def tower(model="Bambu Lab P3C", on=1):
            return self.header(model, f"prime_tower_side_scrape = {on}") + layers + "G1 X25.980 Y219.910\n"
        comment, dip, rise = "; CP TOOLCHANGE SIDE SCRAPE\nM204 S25000\n", "G1 Z8.500\n", "G1  Y221.910  Z10.000\n"
        scrape = comment + dip + "M73 P30 R27\n" + rise
        for model in sequence.SIDE_SCRAPE:
            self.passes(tower(model) + scrape + "G1 X100 Y100\n")
        # The slicer names the place it is at once more, or a speed alone, before the dip.
        for stay in ("G1  X25.980 Y219.910  \n", "G1 F600\n"):
            self.passes(tower() + scrape.replace(dip, stay + dip))
        self.refused(tower() + scrape.replace(dip, "G1 Y219.8\n" + dip), "the nozzle, at Z 8.5 mm")
        low = "the nozzle, at Z 8.5 mm"
        for g in (dip + rise, comment + dip, comment + dip + "M400\n", scrape.replace("  Z10.000", ""), scrape.replace("Y221.910", "Y225"), scrape + dip + "G1 Y223.9 Z10\n",
                  scrape.replace("Z8.500", "Z8.500 E1"), "M622 J1\n" + scrape + "M623\n", "; start printing object, unique label id: 1\n" + scrape):
            with self.subTest(g=g):
                self.refused(tower() + g, low)
        self.refused(tower() + scrape.replace("Z8.500", "Z8.4"), "the nozzle, at Z 8.4 mm")
        self.refused(tower(on=0) + scrape, low)
        self.refused(tower("Bambu Lab X1 Carbon") + scrape, low)

    def test_the_a1_minis_purge_at_the_edge(self):
        before = self.header("Bambu Lab A1 mini").replace("0x0,256x0,256x256,0x256", "0x0,180x0,180x180,0x180") + "; CHANGE_LAYER\nG1 X60 Y60 Z0.2\nG1 X80 Y60 E1\n"
        change = "G1 Z3.2 F1200\nM400\nG1 X180 F18000\nM620.11 S1 I0 E-18 F1200\nM620.1 E F523 T240\nM620.10 A0 F523\nT1\nM73 E99\nG1 Y90 F9000\nM628 S1\nG92 E0\nG1 E18 F523\nM109 S240\nG1 E23.7\n"
        after = "G1 X-3.5 F18000\nG1 X165 Y90\nG1 Z0.2\nG1 X178 Y90 E1\n"
        self.passes(before + change + after)
        for a, b in (("G1 X180", "G1 X179"), ("G1 Y90", "G1 X180 Y90"), ("G1 E18", "G1 X170 E18"), ("G1 E18", "G1 Y100 E18"), ("G1 Y90", "G1 Z3.4\nG1 Y90"), ("T1\n", ""),
                     ("T1\n", "G28 X\n"), ("T1\n", "T1\nG28 X\n"), ("T1\n", "T1\nG150.3\n"), ("T1\n", "T1\nM622 J1\nM400\nM623\n"), ("T1\n", "T1\nM620.1 X10 Y10\n"), ("T1\n", "G91\nG90\nT1\n")):
            with self.subTest(a=a, b=b):
                self.refused(before + change.replace(a, b) + after, "Z 0.2 mm")
        self.refused(before.replace("A1 mini", "A1") + change + after, "Z 0.2 mm")


class ServerTest(unittest.TestCase):
    def test_check_safe_refuses_a_collision(self):
        spec = importlib.util.spec_from_file_location("server", os.path.join(HERE, "..", "pandy_slicer", "server.py"))
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)

        def sliced(g):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("Metadata/plate_1.gcode", g)
            return buf.getvalue()
        good = HEADER.replace("G29", "M1002 gcode_claim_action : 2\nG29") + column() + "G1 Z21\nG1 X200 Y20\nG1 Z0.2\nG1 X201 Y20 E1\n"
        server.check_safe(sliced(good))
        with self.assertRaisesRegex(RuntimeError, "drive the toolhead into what it has printed.*plate_1.gcode.*the toolhead"):
            server.check_safe(sliced(good.replace("G1 X200 Y20", "G1 X60 Y20")))


if __name__ == "__main__":
    unittest.main()
