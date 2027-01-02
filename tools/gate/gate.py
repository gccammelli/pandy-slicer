#!/usr/bin/env python3
"""Decides whether a pull request may merge, from evidence on GitHub alone. Anything missing or unreadable refuses.

  gate.py PR_NUMBER    run by .github/workflows/merge-gate.yml from main, never from the pull request's own copy

The rules are in tools/gate/README.md. This file holds what is this repository's own; core.py is shared with Pandy and its phone add-on.
"""
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import core  # noqa: E402
from core import *  # noqa: E402,F403  the tools and the tests use the shared functions from here

REPO = "gccammelli/pandy-slicer"
SUBJECT = "a server that runs the slicers Bambu Studio and OrcaSlicer (if the image has it) for a phone app"
OTHER_MODELS = ()
GENERATED = ("tests/sequence/*",)
# None of this can change what the image does. Every path that isn't listed counts as code, workflows and this folder too.
NOT_IN_APP = ("docs/*", "*.md", "LICENSE", ".gitignore", ".coderabbit.yaml", ".codecov.yml", ".github/ISSUE_TEMPLATE/*", "pandy_slicer/icon.png", "pandy_slicer/logo.png")
VERSION_FILE = "pandy_slicer/config.yaml"
VERSION_LINES = (r'(?m)^(version: )"[0-9.]+"$',)
BESIDE_VERSION = ("pandy_slicer/CHANGELOG.md",)
CI_CHECKS = ("test", "image", "coverage")
MAKERS = {}
DOCKERFILE = "pandy_slicer/Dockerfile"
ENGINES = {"bambu": "BAMBU_VERSION", "orca": "ORCA_VERSION"}


def app_digest(commit: str) -> str:
    return core.digest(core.app_files(sys.modules[__name__], commit))


def engine_versions(dockerfile: str) -> dict:
    """The engines an image is built with, by the ARG that names each one's version."""
    found = {}
    for engine, arg in ENGINES.items():
        said = re.findall(rf"(?m)^ARG {arg}=([0-9.]+)$", dockerfile)
        if len(said) > 1:
            raise core.Refused(f"{DOCKERFILE} names {arg} {len(said)} times")
        if said:
            found[engine] = said[0]
        elif re.search(rf"{engine}[-_ ]?(slicer|studio)|{arg}", dockerfile, re.I):
            raise core.Refused(f"{DOCKERFILE} mentions {engine}, but no line says ARG {arg}=...")
    if "bambu" not in found:
        raise core.Refused(f"{DOCKERFILE} doesn't name the version of Bambu Studio")
    return found


def requirements(base: str, head: str) -> dict:
    """What a change from [base] to [head] has to prove. An engine that main has is asked for even if the change drops it."""
    _, app, bump = core.changes(sys.modules[__name__], base, head)
    engines = {e for commit in (base, head) for e in engine_versions(core.show(commit, DOCKERFILE))}
    # Merging a new version releases it, so that one slices as well.
    return {"checks": [*CI_CHECKS, *(f"slice-{e}" for e in sorted(engines) if app or VERSION_FILE in core.changes(sys.modules[__name__], base, head)[0])],
            "reviews": not bump}


def engine_problems(_pr: dict, _need: dict, _found: list) -> list:
    """The engines are tested by the workflow's slice-... checks, which core.py looks at with the others."""
    return []


def engine_report(said: dict, _found: list) -> list:
    """(name, problems, what was read) of each engine's slices in the Build workflow, for evidence.py ready."""
    lines = []
    for engine, name in (("bambu", "Bambu Studio"), ("orca", "OrcaSlicer")):
        check = f"slice-{engine}"
        if check in said["need"]["checks"]:
            lines.append((name, core.ci_problems(said["checks"], [check], said["pr"]["head"]["sha"]), f"its test slices passed ({check})"))
        else:
            lines.append((name, [], "not needed, nothing in the image changes or the image doesn't have it"))
    return lines


if __name__ == "__main__":
    sys.exit(core.main(sys.modules[__name__]))
