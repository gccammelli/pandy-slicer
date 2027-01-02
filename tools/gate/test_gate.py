"""What a change to this repository must prove, and that the engine test would notice a wrong slice."""
import io
import json
import re
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKFLOWS = HERE.parents[1] / ".github/workflows"
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import core  # noqa: E402
import gate  # noqa: E402
import slice_fixtures  # noqa: E402
import test_core  # noqa: E402

BAMBU = "ARG BAMBU_VERSION=02.09.02.65\n"
ORCA = "ARG ORCA_VERSION=2.5.5\nCOPY --from=orca /opt/orca-slicer /opt/orca-slicer\n"
CONFIG = 'name: Pandy Slicer\nversion: "1.7.1"\nslug: pandy_slicer\n'


class RequirementsTest(unittest.TestCase):
    commit = test_core.RepositoryTest.commit

    def setUp(self):
        test_core.RepositoryTest.setUp(self)
        self.base = self.commit({gate.DOCKERFILE: BAMBU, gate.VERSION_FILE: CONFIG, "pandy_slicer/server.py": "1", "README.md": "1"})

    def need(self, files):
        need = gate.requirements(self.base, self.commit(files))
        self.base = core.git("rev-parse", "HEAD").decode().strip()
        return [c for c in need["checks"] if c not in gate.CI_CHECKS], need["reviews"]

    def test_code_is_sliced_with_every_engine_of_the_image(self):
        self.assertEqual((["slice-bambu"], True), self.need({"pandy_slicer/server.py": "2"}))
        self.assertEqual((["slice-bambu", "slice-orca"], True), self.need({gate.DOCKERFILE: BAMBU + ORCA}), "the change that brings an engine")
        self.assertEqual((["slice-bambu", "slice-orca"], True), self.need({"pandy_slicer/server.py": "3"}), "and every later one, by itself")
        self.assertEqual((["slice-bambu", "slice-orca"], True), self.need({gate.DOCKERFILE: BAMBU}), "dropping an engine isn't a way out")

    def test_docs_need_no_engine(self):
        self.assertEqual(([], True), self.need({"README.md": "2", "docs/x.png": "x", "pandy_slicer/DOCS.md": "x"}))

    def test_unknown_files_workflows_and_the_gate_count_as_code(self):
        for path in ("something.new", ".github/workflows/build.yml", "tools/gate/slice_fixtures.py", "pandy_slicer/certs/x.cert", "tests/test_server.py"):
            self.assertEqual((["slice-bambu"], True), self.need({path: "x"}), path)

    def test_a_version_bump_is_a_release_so_it_slices_but_needs_no_reviews(self):
        bump = {gate.VERSION_FILE: CONFIG.replace("1.7.1", "1.7.2"), "pandy_slicer/CHANGELOG.md": "## 1.7.2"}
        self.assertEqual((["slice-bambu"], False), self.need(bump))
        self.assertEqual((["slice-bambu"], True), self.need({gate.VERSION_FILE: CONFIG.replace("1.7.1", "1.7.3") + "privileged: true\n"}))
        self.assertEqual((["slice-bambu"], True), self.need({gate.VERSION_FILE: CONFIG.replace("1.7.1", "1.7.4") + "privileged: true\n", "README.md": "3"}))

    def test_an_image_whose_engines_cannot_be_read_refuses(self):
        for text in ("", "ARG BAMBU_VERSION=\n", BAMBU + BAMBU, BAMBU + "COPY --from=orca /opt/orca-slicer /opt/orca-slicer\n", BAMBU + "ARG ORCA_VERSION\n", ORCA):
            with self.subTest(text), self.assertRaises(core.Refused):
                gate.engine_versions(text)

    def test_the_real_dockerfile_can_be_read(self):
        self.assertEqual({"bambu", "orca"}, gate.engine_versions((HERE.parents[1] / gate.DOCKERFILE).read_text()).keys())


class GateTest(unittest.TestCase):
    def test_a_missing_engine_check_refuses(self):
        need = {"checks": ["tests", "slice-bambu", "slice-orca"], "reviews": True}
        sliced = [{**test_core.TESTS, "name": f"slice-{e}"} for e in gate.ENGINES]
        self.assertEqual([], test_core.judge(need=need, checks=(test_core.TESTS, test_core.CHECK, *sliced), rules=gate))
        for left in sliced:
            for spoiled in ([left], [left, {**sliced[1 - sliced.index(left)], "head_sha": test_core.OLD}], [left, {**sliced[1 - sliced.index(left)], "conclusion": "failure"}]):
                self.assertEqual(1, len(test_core.judge(need=need, checks=(test_core.TESTS, test_core.CHECK, *spoiled), rules=gate)))

    def test_the_workflow_makes_the_checks_the_gate_asks_for(self):
        text = (WORKFLOWS / "build.yml").read_text()
        self.assertIn("name: slice-${{ matrix.engine }}\n", text)
        for name in gate.CI_CHECKS:
            self.assertRegex(text, rf"(?m)^  {name}:$")
        said = subprocess.run([sys.executable, HERE / "slice_fixtures.py", "engines"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(sorted(gate.engine_versions((HERE.parents[1] / gate.DOCKERFILE).read_text())), json.loads(said))

    def test_coderabbit_says_when_it_has_finished(self):
        self.assertRegex((HERE.parents[1] / ".coderabbit.yaml").read_text(), r"(?m)^  commit_status: true$")


class SlicedTest(unittest.TestCase):
    """slice_fixtures.problems() on G-code made up here; the workflow runs it on real slices."""
    GOOD = ("; HEADER_BLOCK_START\n; BambuStudio 1.2\n; HEADER_BLOCK_END\nM190 S55\nG28\nG29\n; CHANGE_LAYER\nM620 S0A\nM620 S1A\n; FEATURE: Prime tower\n" + "; FEATURE: Outer wall\n" * 60 +
            "M140 S0\n; curr_bed_type = Textured PEI Plate\n; filament_type = PLA;PLA\n; nozzle_temperature = 220,220\n; printer_model = Bambu Lab X1 Carbon\n; nozzle_diameter = 0.4\n; wall_loops = 4\n")

    def problems(self, gcode=GOOD, info=None, safe=True, engine="bambu", several=True):
        def check_safe(_):
            if not safe:
                raise RuntimeError("unsafe")

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("Metadata/plate_1.gcode", gcode)
        return slice_fixtures.problems(out.getvalue(), info or {"engine": engine}, engine, "1.2", several, {"settings": {"wall_loops": "4"}}, ["PLA", "PLA"], True, check_safe)

    def test_a_right_slice_passes(self):
        self.assertEqual([], self.problems())
        self.assertEqual([], self.problems(info={"plates": []}, several=False), "an image with one engine doesn't name it")

    def test_everything_else_is_noticed(self):
        for old, new in (("BambuStudio 1.2", "BambuStudio 1.1"), ("; BambuStudio 1.2", "; generated by OrcaSlicer 1.2 on x"), ("PLA;PLA", "PLA;PETG"), ("220,220", "220,400"), ("220,220", "220"), ("X1 Carbon", "A1"), ("M190 S55", "M190 S35"), ("Textured PEI", "Cool"),
                         ("; nozzle_diameter = 0.4", "; nozzle_diameter = 0.6"), ("loops = 4", "loops = 2"), ("M620 S1A\n", ""), ("; FEATURE: Prime tower\n", ""), ("; FEATURE: Outer wall\n" * 60, "")):
            with self.subTest(old, new=new):
                self.assertIn(old, self.GOOD)
                self.assertEqual(1, len(self.problems(self.GOOD.replace(old, new))))
        self.assertEqual(1, len(self.problems(safe=False)))
        self.assertEqual(1, len(self.problems(info={"engine": "orca"})))
        self.assertEqual(1, len(self.problems(info={"plates": []})))

    def test_both_spoiled_copies_are_unsafe(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("Metadata/plate_1.gcode", self.GOOD)
        texts = {how: zipfile.ZipFile(io.BytesIO(data)).read("Metadata/plate_1.gcode").decode() for how, data in slice_fixtures.spoiled(out.getvalue()).items()}
        self.assertFalse(re.search("(?m)^G28", texts["without the start sequence"]))
        self.assertIn("M104 S400\n; CHANGE_LAYER", texts["with a nozzle at 400 degrees"])

    def test_the_container_has_no_network(self):
        self.assertIn('"--network", "none"', (HERE / "slice_fixtures.py").read_text())


class AutoMergeTest(unittest.TestCase):
    """auto-merge.yml merges by itself, so it must have no way round a required merge-gate."""

    def test_it_merges_with_the_workflows_own_rights_after_the_required_checks(self):
        text = (WORKFLOWS / "auto-merge.yml").read_text()
        self.assertIn("GH_TOKEN: ${{ github.token }}", text)
        self.assertNotIn("secrets.", text, "another token could be one that the rules make an exception for")
        self.assertNotRegex(text, r"--admin|/merge\b|statuses: write|checks: write")
        self.assertLess(text.index('gh pr checks "$number" --required'), text.index('gh pr merge "$number" --squash --match-head-commit "$head_sha"'))
        self.assertEqual(1, text.count("gh pr merge"))

    def test_no_other_workflow_can_post_the_verdict(self):
        for path in WORKFLOWS.glob("*.yml"):
            if path.name != "merge-gate.yml":
                self.assertNotRegex(path.read_text(), r"statuses: write|write-all", path.name)


if __name__ == "__main__":
    unittest.main()
