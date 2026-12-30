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
import unittest.mock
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

    def test_numbers_and_characters_as_the_app_reads_them(self):
        base = self.finished()
        for g in ("G92 Zinf", "G92 Znan", "G92 Z", "G2 X30 Y30 Inan J1 E1", "G1 Z1_0", "G1 X\u00b2", "G1 X\u2460", "G1\u00a0X40", "\x85G1 X40", "\u2003G1 X40", "G\u0661 X40",
                  "M400\u00a0G1 X40", "M400 \u00a0G1 X40", "M73 P1\u2003G1", "\0G1 X40", "\bG1 X40", "G1\x1b X40", "G1 X40\x7f", "M400 \x0bG1 X40", "\x01M117 a",
                  "G1\u00df", "\uff271 X40", "M206 X\u00b2", "N\u0665 G1 Z0", "N5 \u00c4 X1", "G1 X" + "9" * 400 + "x"):
            with self.subTest(g=g[:40]):
                self.refused(base + g + "\n", "is not written as slicers write it")
                sequence.problems(self.header() + g + "\nG1 X20 E1\n; CHANGE_LAYER\nG1 X30 Y20 Z5 E1\nG1 Z1\nG1 X20\n")  # nor does it crash in the start sequence
        for g in ("M117 Gr\u00f6\u00dfe", "; \u00c4\u2003\u0661", "G1 X40 ; \u00c4", "N5 M117 \u00c4"):
            self.passes(base + g + "\n")
        # Material laid from a place that is no number.
        self.assertTrue(all("G92" in p for p in sequence.problems(base + "G92 X\nG1 Y40 E1\nG1 X400 E1\n")[:2]))
        # Homing and tool changes at a height that is no number.
        for g in ("T1", "G28 X\nG1 X5"):
            self.refused(base + "G92 Z\n" + g + "\n", "is not written as slicers write it")
        for g in ("T1", "G28 X\nG1 X5", "G28"):
            sequence.problems(self.header() + "G1 X20 Y20 Z9\nG1 X30 E1\nG92 Z\n; CHANGE_LAYER\n" + g + "\n")
        # A CR alone ends a line, too.
        crash = base + "G1 X150 Y150\nG1 Z1\nG1 X20 Y20\n"
        for end in ("\r\n", "\r"):
            self.assertEqual(sequence.problems(crash), sequence.problems(crash.replace("\n", end)))
        self.assertTrue(sequence.problems(crash))
        self.refused(base + "; hello\rG1 X150 Y150\rG1 Z1\rG1 X20 Y20\n", "at Z 1 mm")
        # In the start sequence only where it lays material, or has characters that don't belong in a command.
        start = self.header()
        for g in ("G0 Z0x1p3 E1", "G1 X10 Y1f E2", "G1Z5 E1", "G1 X5 X6 E1", "T0 \u00c4", "G1 X5\u00a0Y5", "M400\x1b", "\0G28"):
            self.refused(start + g + "\n; CHANGE_LAYER\n", "is not written as slicers write it")
        for g in ("M117 Gr\u00f6\u00dfe", "G0 Z0x1p3", "G1Z5", "G92 E", "G1 X10 Y1f"):
            self.passes(start + g + "\n; CHANGE_LAYER\n")
        # A height that is no number, or one without end, is told as the app does.
        self.assertEqual(["NaN mm", "9223372036854775807 mm", "-9223372036854775808 mm"], [sequence.mm(v) for v in (math.nan, math.inf, -math.inf)])
        self.assertEqual([1000.0, -0.5, 5.0], [sequence.number_of(v) for v in ("1e3", " -.5 ", "5.")])
        self.assertEqual([None] * 6, [sequence.number_of(v) for v in ("1_000", "inf", "nan", "\u0665", "\u00b2", "")])
        # A setting that is no number is as good as none.
        self.assertEqual((-1e9, -1e9, 1e9, 1e9), sequence.printable_area({"printable_area": "0x0,1_0x5,5x5"}))
        self.assertEqual(0.0, sequence.hop({"z_hop": "\u0665"}))
        self.assertEqual(0.0, sequence.hop({"z_hop": "5\x85"}))
        self.assertEqual("5\x85", sequence.config("; z_hop = 5\x85\n")["z_hop"])
        self.assertEqual(sequence.clearance({}), sequence.clearance({"extruder_clearance_max_radius": "1_000"}))
        # U+0085 is no space at the end of a marker.
        self.assertFalse("\x85" in sequence.TRIMMED)
        self.assertTrue("\u2003" in sequence.TRIMMED and "\t" in sequence.TRIMMED)

    def test_material_laid_after_an_odd_line_in_the_start_sequence_is_refused_for_good(self):
        start, nines = self.header() + "G90\nM83\nG1 X20 Y20 Z2\n", "9" * 400
        then = "G1 X20 Y20 Z5\n; CHANGE_LAYER\nG1 X30 Y20 Z0.2\nG1 X40 E1\n"
        for odd in ("G92 Z", "G92 X", "G92 Z.1.2", "G1 Z3e1", "G1 Z30\nG92 Z", "G1Z9", "G1Z30", f"G1 Z{nines}", f"G1 X{nines}", f"G92 Z{nines}", "G1 Z1e9999", "G1 X5 X6", "G92 E", f"G2 X25 Y25 I{nines} J0"):
            for laid in ("G1 X30 Y20 E1", "G1 E5", "G1 X30 E1\nG1 Z2\nG1 X35 E1", "G2 X30 Y20 I5 J0 E1",
                         # Nor does a relative move name the height, or one the printer may skip.
                         "G91\nG1 X1 Y1 Z1\nG90\nG1 X30 Y20 E1", "M622 J1\nG1 X20 Y20 Z3\nM623\nG1 X30 Y20 E1"):
                with self.subTest(odd=odd[:20], laid=laid):
                    self.refused(f"{start}{odd}\n{laid}\n{then}", "from a height Pandy does not know")
        def silent(g):
            self.assertFalse([p for p in sequence.problems(g) if "from a height" in p], g[-90:])
        for odd in ("G92 Z", "G1Z9", f"G1 Z{nines}"):
            for g in ("", "G1 X30 Y20 Z3\nG1 X30 E1\n", "G1 Z3\nG1 E60\nG1 X25 E1\n", "G1 X-20 E5\n"):
                silent(f"{start}{odd}\n{g}{then}")
        silent(start + "G28\nG1 X20 Y20\nG1 X30 E1\n" + then)
        self.passes(start + "G9111 bedTemp=60 extruderTemp=220\n; CHANGE_LAYER\nG1 X30 Y20 Z0.2\nG1 X40 E1\n")  # another maker's own command

    # Lines a printer that needs no spaces reads as material, or as a command of their own; and ones that hold neither.
    LAYS_GLUED = (
        "G1 X110Y110Z10E100", "G1X110Y110Z10E100", "G1 X110 Y110E100", "G2 X110Y110I5J5E100", "g1x110y110z10e100", "G1 X110Y110E.5", "G1 X110Y110E-1", "G1X110Y110E+1",
        "G1 X110E", "G1X110 E", "G1 XE5", "G1 XYE5", "G1 X110,E5", "G1 F600X110Y110E5", "G1 Z3e1", "N5G1 X110 Y110 Z10 E100", "N5G1X110Y110E100", "N5 G1X110Y110E100",
        "G01X110E5", "G3X110Y110I5J5E1", "G92E0G1X110E5", "G92 E0G1 X110E5",
        # In a move also after a letter that begins no word of it, or within a name.
        "G1 X110Y110Z10SE100", "G1 X110Y110Z10AE100", "G1 X110Y110Z10_E100", "G1 X110 Y110 Z10 QE100", "G01X110Y110SE5", "g1 x110y110se5", "N5G1 X110Y110SE5",
        "N5 G01 X110 TEMPERATURE5", "G0X110QE.5", "G2 X110Y110I5J5SE1", "G003 X110Y110I5J5_e-1", "G92 E0G1 X110SE5", "N-5 G1 X110 Y110 Z10 E100", "N 5 G1 X110 Y110 Z10 E100", "G+1 X110 Y110 E5")
    HIDES_A_COMMAND = (
        "M400G1 X110 Y110 Z10 E100", "M400G1Z0", "T0G1Z0", "1G1 Z0", "G1 X5G1Z0", "M106 S5G1Z0", "G4 P5M104S400", "G28M104S400", "M400M104 S400", "T0M104 S400", "M106 S5M109 S400",
        "M73 P1.M190S150", "G91X0", "g91x0", "N5G91", "N-5 G91", "N5M82", "M83E0", "G18F100", "G20X1", "G091X0", "G90G91")
    HIDES_NOTHING = (
        "G1Z5", "G1 X10Y10", "G92E0", "G92X5E0", "N5G92E0", "G28Z", "G9111 bedTemp=60 extruderTemp=220", "G9111 size_e5=1", "G9111 temperature-5", "G9111 speed1", "G29 size5",
        "M1002 judge_flag g29_before_print_flag", "M1006 A0 B10 L100 M60 N60", "M106 P2S255", "M620 S0A", "M117 G1X5E5", "M117 M104S400")

    def test_what_is_written_without_spaces_is_refused_in_the_start_sequence_too(self):
        start = self.header() + "G90\nM83\nG1 X20 Y20 Z20\n"
        # The print goes on past the pile that such a line may have left.
        then = "\nG1 X20 Y20 Z20\n; CHANGE_LAYER\nG1 X100 Y110 Z0.2\nG1 X120 E1\n"
        for g in (*self.LAYS_GLUED, *self.HIDES_A_COMMAND):
            with self.subTest(g=g):
                self.refused(start + g + then, "is not written as slicers write it")
                self.refused(self.finished() + g + "\n", "is not written as slicers write it")
        for g in self.HIDES_NOTHING:
            with self.subTest(g=g):
                self.passes(start + g + then)

    def test_numbers_beyond_any_place_and_bare_letters_are_refused(self):
        base, start, nines, odd = self.finished(), self.header(), "9" * 400, "is not written as slicers write it"
        for g in (f"G1 X{nines}", f"G1 E{nines}", f"G1 X20 Y20 E-{nines}", f"G1 Y{nines} E1", f"G1 Z-{nines}", f"G92 E0\nG92 E{nines}\nG1 X20 E1", f"G2 X20 Y30 I-{nines} J0", f"G1 F{nines}", f"G2 X30 Y30 I{nines} J1 E1", f"G3 X30 Y30 R{nines} E1", "G1 Z2000000000", f"G92 E{nines}", f"M206 X{nines}"):
            self.refused(base + g + "\n", odd)
        for g in ("G1 E12345678.9 F84000", "G1 X100 Y100 E999999", f"M73 P1 S{nines}", "M204 S1000000", "G4 P4000000", "G4 S999999999"):
            self.assertFalse([p for p in sequence.problems(base + g + "\n") if odd in p], g[:30])
        self.refused(start + f"G1 X20 Y20 Z3\nG1 X30 E{nines}\n; CHANGE_LAYER\n", odd)
        for g in ("M 104 S400", "G 1 Z0", "T 1", "m", "N5 G 1 Z0", "M190*S351", "G1 X20*Z0", "M400*", "N5 G1 X20*7 Z0", "M400*7*8"):
            self.refused(base + g + "\n", odd)
            self.refused(start + g + "\n; CHANGE_LAYER\n", odd)
        self.assertEqual(0.0, sequence.hop({"z_hop": nines}))
        for g in ("N5 G1 X100 Y20 Z30*71", "M400*7 ", "M400*7 ; a*b", "M117 5*x", "G1 X100 ; *Z0", "M620.010 A1\nM109.00"):
            self.passes(base + g + "\n")
        self.refused(base + "G1 Z5\nM620.01 X100 Y100\n", "M620.1 ")
        # Bambu's own start codes lay material before a move names the height after homing or a skippable block: X1, H2, P3C, A1.
        for g in ("G1 Z5\nG0 X0 Y1.5 Z0.8\nM622 J1\nG1 Z1\nM623\nG0 X18 E14.3 F60\n", "G28\nG1 E45 F60\n", "G28 X\nG0 X100 Y-0.5\nG1 X120 E10\n", "G28\nG1 X128 Y254\nG1 E10 F1200\n"):
            self.passes(start + "G90\nM83\n" + g + "G1 X20 Y20 Z5\n; CHANGE_LAYER\nG1 X100 Y100 Z0.2\nG1 X110 E1\n")

    # Towers and objects as points of a line, and scrapes: see the tests of the same names in the app.
    PRIME, WALL = "; FEATURE: Prime tower\n", "; FEATURE: Outer wall\n"
    LOW = "the nozzle, at Z 8.5 mm"

    @staticmethod
    def layers(*lines, first=1, last=50):
        return "".join(f"G1 Z{k * 0.2:.1f}\n" + "".join(name + "".join(f"G1 X{x} Y{y}{' E1' if n else ''}\n" for n, (x, y) in enumerate(points))
                                                          for name, points in lines) for k in range(first, last + 1))

    @staticmethod
    def ring(x0, y0, x1, y1):
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]

    @staticmethod
    def scrape(x, y, dx=0, dy=2, z=10, dip=8.5, dipped=""):
        return f"G1 Z{z + 5}\nG1 X{x} Y{y}\nG1 Z{z}\n; CP TOOLCHANGE SIDE SCRAPE\nM204 S25000\nG1 Z{dip}\n{dipped}G1 X{x + dx} Y{y + dy} Z{z}\n"

    def scraping(self, model="Bambu Lab P3C", on=1):
        return self.header(model, f"prime_tower_side_scrape = {on}") + "; CHANGE_LAYER\n"

    def test_the_scrape_of_the_prime_tower(self):
        tower = self.layers((self.PRIME, self.ring(17, 220, 25, 240)))
        form = self.scrape(21, 217.8, dipped="M73 P30 R27\n")
        for model in sequence.SIDE_SCRAPE:
            self.passes(self.scraping(model) + tower + form + "G1 X100 Y100\n")
        base = self.scraping() + tower
        comment, dip = "; CP TOOLCHANGE SIDE SCRAPE\n", "G1 Z8.5\n"
        # With a fan command on the way, with a speed or the place named once more, and with it written 0.001 mm apart.
        for a, b in ((dip, "M106 S20\n" + dip + "M106 S255\n"), (dip, "G1 F600\n" + dip), (dip, "G1 X21 Y217.8\n" + dip), (dip, "G1 X21.001 Y217.8\n" + dip), (dip, "G1 Z9.8\n")):
            with self.subTest(b=b):
                self.assertIn(a, form)
                self.passes(base + form.replace(a, b))
        low = "the nozzle, at Z 8.5 mm"
        for a, b in ((comment, ""), (dip, dip + "M400\n"), (dip, dip + "G1 Z8.6\n"), (dip, "G1 Y218.5\nG1 Y217.8\n" + dip), (dip, "G1 Z8.5 E1\n"), ("Y219.8 Z10", "Y219.8"), ("X21 Y219.8", "X21.3 Y219.88"),
                     ("Y219.8 Z10", "Y219.8 Z10 E1"), (comment, "M622 J1\n" + comment), (comment, "; start printing object, unique label id: 1\n" + comment)):
            with self.subTest(a=a, b=b):
                self.assertIn(a, form)
                self.refused(base + form.replace(a, b), low)
        self.refused(base + form + dip + "G1 Y221.8 Z10\n", low)
        # A dip that the end of the file leaves down.
        for end in ("", "M204 S25000\n", "; end\n"):
            self.refused(base + "G1 X21 Y217.8\nG1 Z10\n" + comment + dip + end, low)
        self.refused(base + form.replace(dip, "G1 Z8.4\n"), "the nozzle, at Z 8.4 mm")
        self.refused(self.scraping(on=0) + tower + form, low)
        self.refused(self.scraping("Bambu Lab X1 Carbon") + tower + form, low)

    def test_kept_outlines_are_the_newly_built_ones(self):
        r = random.Random(184)
        for n in range(20):
            b, laid = sequence.Bucket("a"), []
            for _ in range(200):
                for k in range(400 if r.random() < 0.08 else r.randrange(4)):
                    top = (r.randrange(1, 60) if r.random() < 0.2 else k % 3 + len(laid) // 200 + 1) * 0.2
                    p = (r.randrange(-40, 40) / 2, r.randrange(-40, 40) / 2)
                    b.add(top, p)
                    laid.append((round(top * 1000) / 1000, p))
                for _ in range(r.randrange(3)):
                    z = r.randrange(-1, 62) * 0.2 + r.choice((0, 0.1))
                    self.assertEqual(set(sequence.hull([p for top, p in laid if top > z])), set(b.above(z)), f"{n}, above {z}")

    def test_heights_are_never_taken_for_lower_than_laid(self):
        r = random.Random(1840)
        def p():
            return r.uniform(-6, 36), r.uniform(4, 46)
        def on_plate(q):
            return 0 <= q[0] <= 30 and 10 <= q[1] <= 40
        for _ in range(300):
            h, lines = sequence.Heights(0, 10, 30, 40), [(p(), p(), 1.2 if r.random() < 0.5 else r.randrange(1, 30) / 10) for _ in range(r.randrange(1, 4))]
            for line in lines:
                h.add(*line)
            # Often right beside one of the lines, anywhere along it.
            (c, d, _), f = lines[0], r.random()
            a = p() if r.random() < 0.5 else (c[0] + (d[0] - c[0]) * f + r.uniform(-0.38, 0.38), c[1] + (d[1] - c[1]) * f + r.uniform(-0.38, 0.38))
            b = a if r.random() < 0.25 else (a[0] + r.uniform(-2, 2), a[1] + r.uniform(-2, 2))
            if any(top > 1.1 and on_plate(c) and on_plate(d) and sequence.segment_segment(a, b, c, d) < 0.55 for c, d, top in lines):
                self.assertFalse(h.clear(a, b, 1.0))
            if all(sequence.segment_segment(a, b, c, d) > 6 for c, d, top in lines):
                self.assertTrue(h.clear(a, b, 1.0))
            self.assertTrue(h.clear(a, b, 3.1))

    def test_only_the_part_of_a_line_on_the_plate_is_mapped(self):
        def lines(*p):
            h = sequence.Heights(0, 10, 30, 40)
            h.add(p[:2], p[2:], 3.0)
            return h

        def clear(h, x, y):
            return h.clear((x, y), (x, y), 1.0)
        for far in (50, 1e4, 999_000):
            for h in (lines(-far, 25, far, 25), lines(far, 25, -far, 25)):
                self.assertEqual([(False, True)] * 31, [(clear(h, x, 25.4), clear(h, x, 32)) for x in range(31)])
            for h in (lines(15 - far, 25 - far, 15 + far, 25 + far), lines(15 + far, 25 + far, 15 - far, 25 - far)):
                self.assertFalse(any(clear(h, x, x + 10.4) for x in range(31)))
        for h in (lines(-1e5, 5, 1e5, 5), lines(-20, 20, 10, 0), lines(40, 0, 40, 100), lines(-3, 9, -3, 9)):
            self.assertTrue(all(clear(h, x, y) for x in range(0, 31, 3) for y in range(10, 41, 3)))
        # Exactly on an edge, also the far ones.
        for x in (0, 30):
            h = lines(x, 12, x, 38)
            self.assertFalse(any(clear(h, abs(x - 0.4), y) for y in range(12, 39)))
        for y in (10, 40):
            h = lines(2, y, 28, y)
            self.assertFalse(any(clear(h, x, 25 + (y - 25) / 15 * 14.6) for x in range(2, 29)))
        # The highest counts, whether it is laid first or last.
        for tops in ((3, 0.5), (0.5, 3)):
            h = sequence.Heights(0, 10, 30, 40)
            for top in tops:
                h.add((5, 25), (25, 25), top)
            self.assertFalse(any(clear(h, x, 25.4) for x in range(5, 26)))
        for far in (1e9, 1e300, math.inf, math.nan):
            self.assertFalse(clear(lines(15, 25, far, 25), 3, 12))
        self.assertFalse(clear(lines(1, 11, 2, 11), math.nan, 25))
        g = self.scraping() + self.layers((self.PRIME, self.ring(17, 220, 25, 240)))
        self.refused(g + self.WALL + "G1 X1000000000 Y100 E1\n" * 50 + "G1 X-1000000000 E1\n" + self.scrape(21, 217.8), self.LOW)
        self.passes(g + self.WALL + "G1 X100 Y100\nG1 X100000 Y100 E1\nG1 X100 Y100\n" * 50 + self.scrape(21, 217.8))

    def test_a_scrape_comes_from_outside_the_tower(self):
        scrape, ring = self.scrape, self.ring
        square = self.scraping() + self.layers((self.PRIME, ring(17, 220, 25, 240)))
        for g in (scrape(21, 217.8), scrape(21, 217.8) * 10, scrape(21, 242.2, dy=-2), scrape(14.8, 230, 2, 0), scrape(27.2, 230, -2, 0), scrape(21, 217.88)):
            with self.subTest(g=g[:30]):
                self.passes(square + g)
        for g in (scrape(21, 230), scrape(21, 230) * 10, scrape(21, 222.2, dy=-2), scrape(25, 230), scrape(21, 218.5), scrape(21, 217.8, dy=0), scrape(21, 217.8, dy=-2), scrape(21, 217.92)):
            with self.subTest(g=g[:30]):
                self.refused(square + g, self.LOW)
        filled = self.scraping() + self.layers((self.PRIME, ring(100, 100, 120, 120)), *((self.PRIME, [(103, 102 + 4 * k), (117, 102 + 4 * k)]) for k in range(5)))
        self.refused(filled + scrape(106, 108, 2, 0), self.LOW)
        self.refused(filled + scrape(101.5, 104, 1, 0), self.LOW)

    def test_a_scrape_may_begin_between_the_ribs_of_a_tall_tower(self):
        scrape = self.scrape
        star = [(60, 90), (80, 107), (100, 90), (104, 94), (90, 112), (104, 130), (100, 134), (80, 117), (60, 134), (56, 130), (70, 112), (56, 94), (60, 90)]
        g = self.scraping() + self.layers((self.PRIME, star))
        self.passes(g + scrape(80, 104.8))
        self.passes(g + scrape(92.2, 112, -2, 0))
        # Over the wall, to a rib, out of the star's middle, and along the gap, where the way out leads through a rib.
        for s in (scrape(80, 105.5), scrape(77, 101.8, -1.6, 1.2), scrape(80, 112), scrape(80, 100, 1.5, 0)):
            self.refused(g + s, self.LOW)
        # Nor out through the gap that every wall has where its line begins and ends: the way out is as wide as the nozzle.
        for w in (1, 3):
            seam = self.scraping() + self.layers((self.PRIME, [(110 + w / 2, 100), (120, 100), (120, 120), (100, 120), (100, 100), (110 - w / 2, 100)])) + scrape(110, 110)
            self.refused(seam, self.LOW) if w == 1 else self.passes(seam)
        c = self.scraping() + self.layers((self.PRIME, [(100, 100), (100, 120), (120, 120), (120, 100)]))
        self.passes(c + scrape(110, 110))
        self.refused(c + scrape(110, 110, dy=-2), self.LOW)

    def test_a_scrape_keeps_clear_of_what_is_not_the_tower(self):
        scrape, ring, layers, prime, wall, low = self.scrape, self.ring, self.layers, self.PRIME, self.WALL, self.LOW
        tower = prime, ring(17, 220, 25, 240)
        square = self.scraping() + layers(tower)
        for near, shape in ((5, ring(19, 200, 23, 212.8)), (2, ring(19, 200, 23, 215.8)), (0.5, ring(19, 200, 23, 217.3)), (-1, ring(19, 200, 23, 218.8)),
                            (5, ring(12, 212.8, 30, 245)), (2, ring(15, 215.8, 27, 242))):
            g = self.scraping() + layers(tower, (wall, shape)) + scrape(21, 217.8)
            with self.subTest(shape=shape):
                self.passes(g) if near == 5 else self.assertTrue(sequence.problems(g))
        box = ring(100, 100, 120, 120) + [p for k in range(5) for p in ((120, 102 + 4 * k), (100, 102 + 4 * k), (100, 104 + 4 * k))]
        first, last = "; start printing object, unique label id: 1\n", "; stop printing object, unique label id: 1\n"
        for start in (self.scraping() + layers((wall, box)), self.scraping() + layers(tower, (wall, box)), self.scraping() + first + layers((wall, box)) + last):
            self.passes(start)
            for g in (scrape(110, 110), scrape(110, 110) * 10, scrape(110, 97.8), scrape(110, 99)):
                self.refused(start + g, low)
        self.refused(self.scraping() + layers((wall, ring(107, 107, 113, 113))) + scrape(110, 109), low)
        self.passes(self.scraping() + layers((wall, ring(102, 102, 118, 118))) + scrape(110, 109))
        # An object that is named as the tower is scraped like one; with a label it is an object, whatever it is named.
        self.passes(self.scraping() + layers((prime, box)) + scrape(110, 97.8))
        self.refused(self.scraping() + layers((prime, box)) + scrape(110, 110), low)
        self.refused(self.scraping() + first + layers((prime, box)) + last + scrape(110, 97.8), low)
        self.refused((square + scrape(21, 217.8)).replace(prime, ""), low)
        brim = self.scraping() + layers((prime, ring(10, 210, 35, 250)), last=1) + layers(tower, first=2, last=8)
        self.passes(brim + scrape(21, 217.8, z=1.6, dip=0.2))
        self.refused(brim + scrape(21, 217.8, z=1.6, dip=0.1), "the nozzle, at Z 0.1 mm")
        # Filament that comes forward before the slicer says what comes next belongs to that; a pile where it begins is in its way.
        between = f"G1 X21 Y220\nG1 Z10\nG1 E1\n{prime}G1 X25 Y220 E1\nG1 X100 Y100\nG1 E1\n{wall}G1 X120 Y100 E1\n"
        self.passes(square + wall + between + prime + scrape(21, 217.8))
        for name in (prime, wall):
            self.refused(square + name + "G1 X21 Y217.8\nG1 Z10\nG1 E1\n" + scrape(21, 217.8), low)
        # A pile that no line begins at stays one, whatever is laid next: a labelled object in between, the tower elsewhere, or
        # nothing.
        pile, more = "G1 Z15\nG1 X21 Y216\nG1 Z10\nG1 E1\nG1 Z15\n", "G1 X17 Y230\nG1 Z10\nG1 X25 Y230 E1\n"
        other = first + "G1 X150 Y150\nG1 Z0.2\nG1 X152 Y150 E1\nG1 Z15\n" + last
        self.passes(square + wall + other + prime + more + scrape(21, 217.8))
        for name in (wall, prime):
            for between in (other, "", "G1 X100 Y100\n"):
                self.refused(square + name + pile + between + prime + more + scrape(21, 217.8), low)
        # Beside the way, 2 mm from it: too near for anything but the tower. It is the tower's if the tower's next line begins
        # nearby, but not across an object, nor from afar.
        aside, following = wall + "G1 Z15\nG1 X23 Y217.8\nG1 Z10\nG1 E1\n", prime + "G1 X21 Y220\nG1 X25 Y220 E1\n"
        self.passes(square + aside + following + scrape(21, 217.8))
        self.refused(square + aside + "G1 Z15\n" + other + "G1 X23 Y217.8\nG1 Z10\n" + following + scrape(21, 217.8), low)
        self.refused(square + aside + prime + "G1 Z15\n" + more + scrape(21, 217.8), low)
        # The filament that comes forward where the next line begins goes with it, also right after an object.
        self.passes(square + wall + other + f"G1 X17 Y220\nG1 Z10\nG1 E.8\n{prime}G1 X25 Y220 E1\n" + scrape(21, 217.8))
        # Without the plate's size, or with an odd one, there is no telling what is near.
        self.refused((square + scrape(21, 217.8)).replace("; printable_area", "; area"), low)
        self.refused((square + scrape(21, 217.8)).replace("256x0", "2560x0"), low)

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

    def test_check_safe_refuses_what_prints_into_the_prime_tower(self):
        spec = importlib.util.spec_from_file_location("server", os.path.join(HERE, "..", "pandy_slicer", "server.py"))
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        gcode = HEADER.replace("G29", "M1002 gcode_claim_action : 2\nG29") + column()
        for listed in (b"{}", None):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("Metadata/plate_1.gcode", gcode)
                if listed:
                    z.writestr("Metadata/plate_1.json", listed)
            with unittest.mock.patch.object(server.sequence, "in_tower", create=True, return_value="It is in the tower.") as in_tower:
                with self.assertRaisesRegex(RuntimeError, "isn't safe to print: It is in the tower"):
                    server.check_safe(buf.getvalue())
            self.assertEqual(listed, in_tower.call_args.args[0])


class InTowerTest(unittest.TestCase):
    """Whether something prints where the prime tower does: the lines of both, layer by layer."""
    TOWER = {"id": 1000, "name": "wipe_tower", "bbox": [15, 219.6, 50.4, 246]}
    HERE = "X 15 to 50 mm, Y 220 to 246 mm"
    SAID = f"An object stands where the prime tower prints: {HERE}. Move it away from there and slice again."
    SOLID = ("Prime tower", [(18, 222 + k, 48, 222 + k) for k in range(21)])
    HOLLOW = ("Prime tower", [(18, 222, 48, 222), (48, 222, 48, 244), (48, 244, 18, 244), (18, 244, 18, 222)])
    PIN = ("Outer wall", [(29, 223, 35, 223), (35, 223, 35, 229)])

    @staticmethod
    def layer(*features):
        return "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\n" + "".join(
            f"; FEATURE: {name}\n" + "".join(f"G1 X{x} Y{y} F9000\nG1 X{a} Y{b} E.5\n" for x, y, a, b in lines)
            for name, lines in features)

    def said(self, gcode, *entries):
        return sequence.in_tower(json.dumps({"bbox_objects": entries or [self.TOWER]}).encode(), "M83\n" + gcode)

    def test_what_prints_into_the_tower_is_refused(self):
        self.assertEqual(self.SAID, self.said(self.layer(self.SOLID, self.PIN)))
        self.assertEqual(self.SAID, self.said(self.layer(self.PIN, self.SOLID)))
        self.assertEqual(self.SAID, self.said(self.layer(self.SOLID, ("Support", [(29, 223, 35, 223)]))))
        # An arch with a leg in the tower, or a loose piece: the rest of the object stands elsewhere.
        self.assertEqual(self.SAID, self.said(self.layer(self.SOLID, ("Inner wall", [(129, 23, 135, 23)])) + self.layer(self.SOLID, self.PIN)))

    def test_what_does_not_is_fine(self):
        for features in ([self.SOLID, ("Outer wall", [(100, 100, 120, 100), (60, 200, 60, 250)])],
                         [self.HOLLOW, ("Outer wall", [(29, 226, 35, 226), (35, 226, 35, 232)])],
                         [self.SOLID, ("Outer wall", [(48.4, 230, 60, 230)])],
                         [self.SOLID, ("Custom", self.PIN[1]), ("Skirt", self.PIN[1])]):
            self.assertIsNone(self.said(self.layer(*features)), features[1:])
        self.assertIsNone(self.said(self.layer(self.SOLID) + self.layer(self.PIN)), "above the tower")
        self.assertIsNone(self.said("G1 X29 Y223\nG1 X35 E1\n" + self.layer(self.SOLID)), "before the first feature")
        both = self.layer(self.SOLID, self.PIN)
        self.assertIsNone(self.said(both, {"id": 1, "name": "a", "bbox": [29, 223, 35, 229]}), "no tower")
        self.assertIsNone(self.said(both, {**self.TOWER, "id": 1}), "an object somebody named so")

    def test_every_kind_of_move_counts(self):
        def after(moves):
            return self.said(self.layer(self.SOLID) + "; FEATURE: Outer wall\n" + moves)
        for moves in ("G1 X30 Y230\nG2 X30 Y230 I4 J0 E1", "G1 X30 Y230\nG3 X30 Y230 I4 E1", "G1 X30 Y230\nG3 X38 Y230 I4 J0 E1",
                      "G1 X30 Y230\nG2 X38 Y230 I4 J0 E1", "G1 X30 Y230\nG2 X36 Y230 E1", "G1 X30 Y230\nG91\nG1 X6 E1",
                      "G1 X-30 Y+230\nG92 X30\nG1 X36 E1", "M82\nG92 E5\nG1 X30 Y230\nG1 X36 E5.5", "G1X30Y230\nG1X36E1",
                      "G1 X30 Y226\nG01 Y232 E1"):
            self.assertEqual(self.SAID, after(moves), moves)
        for moves in ("G1 X130 Y130\nG2 X130 Y130 I4 J0 E1", "G1 X30 Y230\nG1 X36 E-1\nG1 E1\nG0 X30 E1\nG29.1 X36 E1\nG4 X30 E1",
                      "M82\nG92 E5\nG1 X30 Y230\nG1 X36 E4.5\nG1 X30 E4.5", "G92 E0\nG1 E5\nM82\nG1 X30 Y230\nG1 X36 E4", "G1 X130 Y230\nG91\nG1 X6 Y-1 E1\nG90\nG1 X130 E1"):
            self.assertIsNone(after(moves), moves)
        marked = "; CHANGE_LAYER\n; WIPE_TOWER_START\nG1 X20 Y230\nG1 X40 Y230 E1\n; WIPE_TOWER_END\n"
        self.assertIsNone(self.said(marked))
        self.assertEqual(self.SAID, self.said(marked + "; FEATURE: Outer wall\nG1 X30 Y230\nG1 X36 Y230 E1"))

    def test_a_tower_that_cannot_be_checked_is_refused(self):
        said = f"Pandy Slicer couldn't check whether something prints in the prime tower's place: {self.HERE}. Keep that place free and slice again."
        self.assertEqual(said, self.said(""))
        self.assertEqual(said, self.said(self.layer(self.PIN)), "no line of the tower")
        with unittest.mock.patch.object(sequence, "squares_of", side_effect=MemoryError):
            self.assertEqual(said, self.said(self.layer(self.SOLID, self.PIN)))
        for odd in ([50, 220, 15, 246], [0, 0, 9e9, 9e9], [15, 220, 50, float("nan")]):
            self.assertIsNotNone(self.said(self.layer(self.SOLID), {**self.TOWER, "bbox": odd}), odd)

    def test_a_list_that_does_not_tell_refuses_nothing(self):
        both = self.layer(self.SOLID, self.PIN)
        for plate in (None, b'{"bbox_objects":[]}', b'{"bbox_objects":[{"name":"a","id":1}]}'):
            self.assertIsNone(sequence.in_tower(plate, both), plate)

    def test_a_list_that_cannot_be_read_is_refused(self):
        both = self.layer(self.SOLID, self.PIN)
        for plate in (b"", b"{}", b"[]", b"\xff", b"[" * 100000, b'{"bbox_objects":3}', b'{"bbox_objects":[3]}',
                      b'{"bbox_objects":[{"name":"wipe_tower","id":1000}]}'):
            self.assertIn("list of objects can't be read", sequence.in_tower(plate, both), plate[:60])
        for odd in ({**self.TOWER, "bbox": [1, 2]}, {**self.TOWER, "id": float("inf")}, {**self.TOWER, "bbox": ["left", 2, 3, 4]}):
            self.assertIn("list of objects can't be read", self.said(both, odd, self.TOWER), odd)

    def test_a_tower_past_the_edge_of_the_plate_is_refused(self):
        for area, refused in (("0x0,256x0,256x256,0x256", False), ("0x0,40x0,40x256,0x256", True), ("0x0,256x0,256x230,0x230", True)):
            said = self.said(self.layer(self.SOLID) + f"; CONFIG_BLOCK_START\n; printable_area = {area}\n; CONFIG_BLOCK_END\n")
            self.assertEqual(refused, said is not None and "past the edge of the plate" in said, (area, said))


if __name__ == "__main__":
    unittest.main()
