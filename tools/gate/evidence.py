#!/usr/bin/env python3
"""Runs the checks a pull request needs and posts what they gave, for the merge gate to judge (tools/gate/README.md).

  evidence.py status PR                             what the gate would say now
  evidence.py ready  PR COMMIT                      every condition of merging that commit, one line each; fails if one is missing
  evidence.py review PR [--model M] [--answers F]   ask the reviewers; F answers their earlier findings
  evidence.py same                                  whether the shared files are the same in all three repositories

Run it in a clean checkout of the pull request's newest commit. For someone else's, run main's copy on it
(tools/gate/README.md): its own copy would run with your account before anything is checked. The engines are tested by the Build workflow (slice_fixtures.py).
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import reviewing  # noqa: E402

if __name__ == "__main__":
    reviewing.main(__doc__)
