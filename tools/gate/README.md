# Merging

The `merge-gate` status says whether a pull request may merge. It compares the pull request with main, works out what the change must prove and
looks for the proof on GitHub. Missing, damaged or outdated proof refuses. **Until the settings below are switched on it only informs.**

## What a pull request must prove

| The change | Needs |
|---|---|
| Anything | `test`, `image` and `coverage` pass, the branch contains the newest main, every review thread is resolved, it isn't a draft |
| Anything but a version bump | two reviews by different models with nothing left to fix, and a finished CodeRabbit review, all of the exact commit |
| Anything but docs | `slice-bambu` and `slice-orca` pass: the commit's own image is built, and each engine in it slices six small projects |
| Work from someone else's account or fork, Dependabot's and the workflows' too | the maintainer's approving review of the exact commit |

A version bump is a change of `version` in `config.yaml`, with `CHANGELOG.md`, and of nothing else. A path the gate doesn't know counts as code (`NOT_IN_APP` in `gate.py`), and so do the workflows and this folder. The gate reads the engines
from the Dockerfile, so an engine is asked for from the change that adds it. One that main has is asked for even if a change drops it: to
remove an engine, first take it out of `gate.py`.

A CodeRabbit check that is green because the review was skipped or rate-limited doesn't count: wait, then comment `@coderabbitai review`. A pull
request of the maintainer's account with the label `needs-maintainer-approval` waits until the maintainer takes it off. One that a workflow opened starts no
checks: close and reopen it.

The status is posted within a minute or so of a push, comment, review or finished check. What GitHub doesn't report to a workflow (a resolved thread)
is picked up by a run every 15 minutes. To judge at once: Actions › Merge gate › Run workflow. A rule that isn't met is a failed status, never a failed run.

## Producing the proof

In a clean checkout of the pull request's newest commit:

    python3 tools/gate/evidence.py review PR [--answers FILE]    # answer wrong findings; the reviewer decides
    python3 tools/gate/evidence.py status PR                     # what is still missing
    python3 tools/gate/evidence.py ready PR COMMIT               # right before the merge: every condition of exactly this commit, one line each

`review` asks two or more models through OpenCode, which can only read a copy of the committed files. A reviewer that is asked again about the same commit
gets its own findings back along with the answers. A pass that didn't judge them doesn't count, so nobody can ask until the answer suits them. Each posts a
record as a comment. For someone else's pull request, read the change first, then run main's copy of the tools on it with `PANDY_CHECKOUT=<folder>`:
they refuse until the maintainer has approved that commit.

Run `ready` with the whole SHA right before a merge. It reads everything from GitHub anew and fails if anything is missing. Then merge with a command of its
own, not chained to another one, so that it is seen and judged by itself: `gh pr merge PR --squash --match-head-commit COMMIT`.

A change can't hide from its reviewers: the diff is made without the change's own `.gitattributes`, and the copy holds every file exactly as it was
committed. A change with a link in it, or with a zero byte in a text file, gets no review. This needs git 2.41 or newer.

## The engine test

`slice_fixtures.py` runs in the Build workflow, once for each engine. It starts the image as Home Assistant does, but without any network,
so no printer can be reached. It sends the server six projects that it makes itself: a plain model, a project with two filaments, one for another
printer, one with loaded spools, one for a printer with two nozzles and one with a changed setting. It checks the engine and its version,
the printer, the build plate, the filaments, the temperatures, the tool changes, the prime tower and the setting in the G-code. Then it runs the server's own safety
check on the file, and on two spoiled copies, which the check must refuse.

To try it here: `docker build -t pandy-slicer pandy_slicer && python3 tools/gate/slice_fixtures.py bambu`

## Releasing

Merging a new `version` in `config.yaml` is the release: Home Assistant offers it from main. So the merge gate is the release gate, and a version
bump slices with every engine again. There is no other step to guard.

## The files

`core.py`, `reviewing.py` and `test_core.py` are the same in pandy, pandy-slicer and pandy-slicer-plugin: change them in all three. `evidence.py same` compares
them with each main. What is this repository's own is in `gate.py`, `evidence.py` and `slice_fixtures.py`.

## Switching it on

Nothing here changes a setting. When the open pull requests can meet the rules, the owner changes these in Settings › Rules › Rulesets:

1. **"main: changes through pull requests"** (ruleset 25458522):
   - Bypass list: remove "Repository admin". As long as it is there, the maintainer's account can merge past every check.
   - Require status checks: `merge-gate`, `test`, `image` and `coverage`, each with the source "GitHub Actions" (integration 15368). Without the source, any app or token could post them.
   - Require branches to be up to date before merging: on.
   - Require conversation resolution before merging: on.
   - Allowed merge methods: squash only. One commit on main is then one pull request.
2. "main: no force-push or deletion": leave as it is, without a bypass.

**Auto-merge can't get round it.** `auto-merge.yml` merges with the workflow's own token, which no rule makes an exception for, and only after `gh pr checks --required`
passes. Until `merge-gate` is required, it merges as before, without asking the gate. Dependabot's pull requests will wait for the maintainer's approval.

## What this can't prove

- The records come from the maintainer's account. A script writes them, but whoever holds that account could forge one.
- Anyone who can push to this repository counts as the maintainer: GitHub doesn't record reliably who pushed a commit.
- A branch in this repository can carry a workflow of its own that posts a green status. The reviews are what would notice.
- The owner can change the settings above at any time.
- Work that someone else asked for but the maintainer's account made looks like the maintainer's own. The label `needs-maintainer-approval` is what marks it.
- `review-changed.yml` runs the pull request's own copy. Where it doesn't run, a new commit has no verdict until the next scheduled run.
- Withdrawing an approval, a label or a record takes the gate a minute to notice. To stop a merge at once, make it a draft.
- Reviews prove that two models read the change and raised nothing they wanted fixed, not that it is right. They run as the maintainer's user:
  OpenCode's own permissions hold them to reading.
- `slice-…` runs the pull request's own copy of the workflow and of `slice_fixtures.py`. A change that weakens them would pass its own check; the
  reviews are what would notice.
- The test shows that small projects slice and pass the server's own safety check, not that every project does.
- CodeRabbit's check only appears since `.coderabbit.yaml` turns it on; without it the gate refuses.
