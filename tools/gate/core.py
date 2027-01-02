"""The part of the merge gate that is the same in pandy, pandy-slicer and pandy-slicer-plugin; `evidence.py same` compares them.

What a repository's own changes must prove is in its gate.py: REPO, SUBJECT, NOT_IN_APP, VERSION_FILE, VERSION_LINES, BESIDE_VERSION,
CI_CHECKS, MAKERS, requirements() and engine_problems(). Anything missing or unreadable refuses.
"""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from fnmatch import fnmatch

MAINTAINER = "gccammelli"
MARKER = "<!-- pandy-evidence:v1 -->"
STATUS = "merge-gate"
WAITS = "needs-maintainer-approval"  # the label on work that a bot made of someone else's request
GATE = "tools/gate/gate.py"
MIN_REVIEW_MODELS = 2
ACTIONS_APP = 15368  # GitHub Actions: a check by any other app with the same name doesn't count


class Refused(Exception):
    """The evidence can't be read, so nothing is allowed."""


# ---- the commit

def git(*args) -> bytes:
    run = subprocess.run(["git", *args], capture_output=True)
    if run.returncode:
        raise Refused(f"git {args[0]} failed: {run.stderr.decode(errors='replace').strip()}")
    return run.stdout


def tree(commit: str) -> dict:
    """path -> "mode blob" for every file of [commit]."""
    files = {}
    for entry in git("ls-tree", "-r", "-z", commit).decode().split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split(" ")
            files[path] = f"{mode} {blob}"
    return files


def show(commit: str, path: str) -> str:
    return git("show", f"{commit}:{path}").decode()


def digest(files: dict) -> str:
    return hashlib.sha256("\n".join(f"{p}\0{v}" for p, v in sorted(files.items())).encode()).hexdigest()


def words(source: str) -> list:
    """What a Python file says, without comments, docstrings and layout. The same in every version of Python from 3.11 on:
    some split an f-string into parts and some don't, so it is taken as it is written."""
    lines, found, starts = source.splitlines(keepends=True), [], []
    for t in tokenize.generate_tokens(io.StringIO(source).readline):
        name = tokenize.tok_name[t.type]
        if name.endswith("STRING_START"):
            starts.append(t.start)
        elif name.endswith("STRING_END"):
            (row, column), (last, end) = starts.pop(), t.end
            if not starts:
                found.append("".join([*lines[row - 1:last - 1], lines[last - 1][:end]])[column:])
        elif name in ("NEWLINE", "INDENT", "DEDENT"):
            # A text that is a statement of its own does nothing.
            if name == "NEWLINE" and found and found[-1][:1] in "\"'" and (len(found) == 1 or found[-2] in ("NEWLINE", "INDENT", "DEDENT")):
                found.pop()
            else:
                found.append(name)
        elif not starts and name not in ("COMMENT", "NL", "ENDMARKER"):
            found.append(t.string)
    return found


def maker(rules, kind: str, read) -> str:
    """The hash of the code that makes records of this [kind]; [read] gives a file's text."""
    return hashlib.sha256(json.dumps([words(read(path)) for path in rules.MAKERS[kind]]).encode()).hexdigest()


def in_app(rules, path: str) -> bool:
    return not any(fnmatch(path, p) for p in rules.NOT_IN_APP)


def without_version(rules, text: str) -> str:
    for line in rules.VERSION_LINES:
        text = re.sub(line, r"\g<1>0", text)
    return text


def app_files(rules, commit: str) -> dict:
    """The files that decide what users get, the version number apart: a bump alone needs no new test."""
    files = {p: v for p, v in tree(commit).items() if in_app(rules, p)}
    files[rules.VERSION_FILE] = hashlib.sha256(without_version(rules, show(commit, rules.VERSION_FILE)).encode()).hexdigest()
    return files


def changes(rules, base: str, head: str) -> tuple:
    """Between two commits: the paths that changed, those of them that are part of the app, and whether it is a version bump alone."""
    before, after = tree(base), tree(head)
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    old, new = app_files(rules, base), app_files(rules, head)
    app = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    beside = {p for p in changed if any(fnmatch(p, b) for b in rules.BESIDE_VERSION)}
    # A changed mode (a link, a script) isn't a bump, whatever the text says.
    mode = before.get(rules.VERSION_FILE, "").split(" ")[0] != after.get(rules.VERSION_FILE, "").split(" ")[0]
    return changed, app, rules.VERSION_FILE in changed and changed - beside == {rules.VERSION_FILE} and not app and not mode


# ---- the evidence

def records(comments: list) -> list:
    """The evidence in [comments], oldest first. A damaged record is an error, not a missing one."""
    found = []
    for comment in sorted(comments, key=lambda c: (c["created_at"], c["id"])):
        body = comment["body"] or ""
        if MARKER not in body or comment["user"]["login"] != MAINTAINER:
            continue
        blocks = re.findall(r"```json\n(.*?)\n```", body, re.S)
        try:
            # Two would leave open which one counts: text quoted in a comment must never pass for its record.
            (block,) = blocks
            record = json.loads(block)
            if not isinstance(record, dict) or not all(isinstance(record[k], str) for k in ("kind", "commit", "app")):
                raise ValueError
        except (KeyError, ValueError):
            raise Refused(f"Evidence comment {comment['id']} is damaged; fix or delete it")
        found.append(record)
    return found


def latest(found: list, kind: str, key: str) -> dict:
    return {r.get(key): r for r in found if r["kind"] == kind}


def same_model(name) -> str:
    """One model can be offered by several providers, and free as well."""
    return str(name or "").split("/")[-1].removesuffix("-free")


def failed_reviews(found: list, head: str, model: str) -> list:
    return [r for r in found if r["kind"] == "review" and r["commit"] == head and same_model(r.get("model")) == model and r.get("passed") is not True]


def review_problems(found: list, head: str) -> list:
    reviews = latest([{**r, "model": same_model(r.get("model"))} for r in found if r["commit"] == head], "review", "model")
    problems = [f"the review by {m} found problems that are still open" for m, r in sorted(reviews.items(), key=str) if r.get("passed") is not True]
    # Asking again until the answer is a pass proves nothing: it must have judged its own earlier findings.
    problems += [f"the review by {m} passed without judging its earlier findings on this commit" for m, r in sorted(reviews.items(), key=str)
                 if r.get("passed") is True and not {f.get("transcript_sha256") for f in failed_reviews(found, head, m)} <= set(r.get("judged") or [])]
    passed = [m for m, r in reviews.items() if m and r.get("passed") is True and r.get("transcript_sha256")]
    if len(passed) < MIN_REVIEW_MODELS:
        problems.append(f"{len(passed)} of {MIN_REVIEW_MODELS} reviews by different models passed on this exact commit")
    return problems


def coderabbit_problems(checks: list, comments: list, reviews: list, head: str) -> list:
    """Its check also turns green when a review was skipped or rate-limited, so look for the review itself."""
    runs = [c for c in checks if c["name"] == "CodeRabbit" and c["app"]["slug"] == "coderabbitai" and c["head_sha"] == head]
    run = max(runs, key=lambda c: c["started_at"] or "", default=None)
    if not run or run["status"] != "completed":
        return ["CodeRabbit hasn't finished reviewing this commit"]
    if run["conclusion"] != "success" or "Review completed" not in ((run.get("output") or {}).get("summary") or ""):
        return ["CodeRabbit didn't complete a review of this commit"]
    covered = any(r["user"]["login"] == "coderabbitai[bot]" and r["commit_id"] == head for r in reviews)
    for comment in comments:
        if comment["user"]["login"] == "coderabbitai[bot]":
            for text in re.findall(r"<!-- final_review_risk_coverage:(\{.*?\}) -->", comment["body"] or ""):
                try:
                    coverage = json.loads(text)
                except ValueError:
                    continue
                covered |= coverage.get("coveredCommitId") == head and coverage.get("kind") == "reviewed"
    return [] if covered else ["CodeRabbit doesn't say it reviewed this exact commit"]


def ours(pr: dict) -> bool:
    return pr["user"]["login"] == MAINTAINER and (pr["head"]["repo"] or {}).get("full_name") == pr["base"]["repo"]["full_name"]


def approved(reviews: list, head: str) -> bool:
    """Whether the maintainer approved exactly this commit. A label would still be there after the next push."""
    own = [r for r in reviews if r["user"]["login"] == MAINTAINER and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")]
    return bool(own) and own[-1]["state"] == "APPROVED" and own[-1]["commit_id"] == head


def check_runs(repo: str, commit: str) -> list:
    """Every run of every check on a commit. By itself GitHub leaves out those that were run again."""
    return pages(f"repos/{repo}/commits/{commit}/check-runs?filter=all", "check_runs")


def ci_problems(checks: list, names, head: str) -> list:
    """The repository's own workflows on this commit. The newest run of each counts; one that was skipped proves nothing.
    GitHub tests a pull request merged into main, but files the checks under the pull request's own newest commit."""
    problems = []
    for name in names:
        runs = [c for c in checks if c["name"] == name and c["app"]["id"] == ACTIONS_APP and c["head_sha"] == head]
        newest = max(runs, key=lambda c: c["started_at"] or "", default=None)
        if not newest or newest["status"] != "completed":
            problems.append(f"the check {name} hasn't finished on this commit")
        elif newest["conclusion"] != "success":
            problems.append(f"the check {name} didn't pass ({newest['conclusion']})")
    return problems


def judge(rules, pr: dict, need: dict, behind: bool, unresolved: int, comments: list, checks: list, reviews: list) -> list:
    """Every reason not to merge; empty means it may. [need] is what the repository's requirements() said."""
    head, problems = pr["head"]["sha"], []
    if not ours(pr) and not approved(reviews, head):
        problems.append("it comes from someone else and needs the maintainer's approving review of this exact commit")
    elif ours(pr) and WAITS in {label["name"] for label in pr["labels"]}:
        problems.append(f"it waits for the maintainer (label {WAITS})")
    if pr["draft"]:
        problems.append("it is a draft")
    if behind:
        problems.append("the branch doesn't contain the newest main")
    if unresolved:
        problems.append(f"{unresolved} review thread{'s are' if unresolved > 1 else ' is'} still open")
    problems += ci_problems(checks, need["checks"], head)
    found = records(comments)
    if need["reviews"]:
        problems += coderabbit_problems(checks, comments, reviews, head) + review_problems(found, head)
    return problems + rules.engine_problems(pr, need, found)


# ---- GitHub

def api(path: str, *args):
    run = subprocess.run(["gh", "api", path, *args], capture_output=True, text=True)
    if run.returncode:
        raise Refused(f"GitHub didn't answer {path.split('?')[0]}: {run.stderr.strip()[:200]}")
    return json.loads(run.stdout) if run.stdout.strip() else None


def pages(path: str, key=None) -> list:
    out, page = [], 1
    while True:
        data = api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        batch = data[key] if key else data
        out += batch
        if len(batch) < 100:
            return out
        page += 1


THREADS = """query($owner: String!, $name: String!, $number: Int!, $after: String) { repository(owner: $owner, name: $name) {
  pullRequest(number: $number) { reviewThreads(first: 100, after: $after) { nodes { isResolved } pageInfo { hasNextPage endCursor } } } } }"""


def unresolved_threads(repo: str, number: int) -> int:
    owner, name = repo.split("/")
    count, after = 0, ()
    while True:
        said = api("graphql", "-f", f"query={THREADS}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}", *after)
        threads = said["data"]["repository"]["pullRequest"]["reviewThreads"]
        count += sum(t["isResolved"] is not True for t in threads["nodes"])
        if not threads["pageInfo"]["hasNextPage"]:
            return count
        after = ("-f", f"after={threads['pageInfo']['endCursor']}")


def gather(rules, repo: str, number: int) -> dict:
    """Everything GitHub says about a pull request that judge() goes by, read now."""
    pr = api(f"repos/{repo}/pulls/{number}")
    head = pr["head"]["sha"]
    for other in pages(f"repos/{repo}/pulls?state=open&base=main"):
        if other["head"]["sha"] == head and other["number"] != number:  # their labels and reviews differ, but the verdict is the commit's
            raise Refused(f"#{other['number']} is open with the same commit; close one of them")
    main = f"origin/{pr['base']['ref']}"
    git("fetch", "-q", "origin", f"refs/pull/{number}/head", f"+refs/heads/{pr['base']['ref']}:refs/remotes/{main}")
    base = git("merge-base", head, main).decode().strip()
    return {"pr": pr, "need": rules.requirements(base, head), "behind": base != git("rev-parse", main).decode().strip(), "unresolved": unresolved_threads(repo, number),
            "comments": pages(f"repos/{repo}/issues/{number}/comments"), "checks": check_runs(repo, head), "reviews": pages(f"repos/{repo}/pulls/{number}/reviews")}


def evaluate(rules, repo: str, number: int) -> tuple:
    said = gather(rules, repo, number)
    return said["pr"]["head"]["sha"], said["need"], judge(rules, **said)


def report(rules, said: dict, commit: str, required: list, statuses: list) -> list:
    """(whether it holds, what was read) for each condition of merging exactly [commit]. [required]: the checks main's rules ask for;
    [statuses]: those of the commit. Whatever judge() refuses is in it, also what has no line of its own."""
    pr, need, head = said["pr"], said["need"], said["pr"]["head"]["sha"]
    lines, known = [(head == commit, f"commit: the pull request is at {head}" + ("" if head == commit else f", not at {commit}"))], []

    def line(name, problems, good):
        known.extend(problems)
        lines.append((not problems, f"{name}: {'; '.join(problems) or good}"))

    def run(name):
        newest = max((c for c in said["checks"] if c["name"] == name and c["app"]["id"] == ACTIONS_APP and c["head_sha"] == head), key=lambda c: c["started_at"] or "")
        return f"{newest['conclusion']}, finished {newest['completed_at']}"

    for name in need["checks"]:
        problems = ci_problems(said["checks"], [name], head)
        line(f"check {name}", problems, problems or run(name))
    for name in sorted(set(required) - set(need["checks"])):
        newest = max((s for s in statuses if s["context"] == name), key=lambda s: s["created_at"], default=None)
        problems = ci_problems(said["checks"], [name], head) if not newest else [] if newest["state"] == "success" else [f"it is at {newest['state']}"]
        line(f"required check {name}", problems, newest["state"] if newest else problems or run(name))
    found = records(said["comments"])
    if need["reviews"]:
        problems = review_problems(found, head)
        models = sorted({same_model(r.get("model")) for r in found if r["kind"] == "review" and r["commit"] == head and r.get("passed") is True})
        line("model reviews", problems, f"passed by {', '.join(models)}")
        line("CodeRabbit", coderabbit_problems(said["checks"], said["comments"], said["reviews"], head), "completed a review of this commit")
    else:
        lines.append((True, "model reviews and CodeRabbit: not needed, this only raises the version"))
    for name, problems, good in rules.engine_report(said, found):
        line(name, problems, good)
    line("review threads", [f"{said['unresolved']} still open"] if said["unresolved"] else [], "none open")
    if said["unresolved"]:
        known += [p for p in judge(rules, **said) if "review thread" in p]
    closed = [] if pr["state"] == "open" and pr["base"]["ref"] == "main" else ["it isn't open into main"]
    line("pull request", closed + [p for p in judge(rules, **said) if p not in known], "open, not a draft, contains the newest main")
    return lines


def required_checks(repo: str) -> list:
    """What main's rules on GitHub ask for."""
    return [c["context"] for rule in pages(f"repos/{repo}/rules/branches/main") if rule["type"] == "required_status_checks" for c in rule["parameters"]["required_status_checks"]]


def verdicts(repo: str, commit: str) -> list:
    """The gate's own statuses on a commit, newest first. Only a workflow's token can post as github-actions[bot]."""
    return [s for s in pages(f"repos/{repo}/commits/{commit}/statuses") if s["context"] == STATUS and s["creator"]["login"] == "github-actions[bot]"]


def main(rules) -> int:
    """gate.py PR_NUMBER, run by .github/workflows/merge-gate.yml from main, never from the pull request's own copy."""
    repo, number = os.environ["GITHUB_REPOSITORY"], int(sys.argv[1])
    pr = api(f"repos/{repo}/pulls/{number}")
    # The verdict is the commit's, so one about a change into another branch, which may need less, would count for main too.
    if pr["state"] != "open" or pr["base"]["ref"] != "main":
        print("Not an open pull request into main: nothing to decide.")
        return 0
    try:
        head, need, problems = evaluate(rules, repo, number)
    except Exception as e:  # noqa: BLE001 - whatever it is, such as a pull request's file that can't be parsed, the verdict is no
        head, need, problems = api(f"repos/{repo}/pulls/{number}")["head"]["sha"], None, [str(e) or type(e).__name__]
    lines = [f"Commit {head}", f"Needs: {json.dumps(need)}", *(f"- {p}" for p in problems)] + ([] if problems else ["May merge."])
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("\n".join(lines) + "\n")
    state, text = ("failure", f"{len(problems)} missing: {problems[0]}"[:140]) if problems else ("success", "All evidence is there")
    if os.environ.get("GATE_POST") == "1":
        # A commit takes 1000 statuses at most, and this runs on a schedule as well: say nothing twice.
        said = verdicts(repo, head)
        if not said or (said[0]["state"], said[0]["description"]) != (state, text):
            api(f"repos/{repo}/statuses/{head}", "-f", f"state={state}", "-f", f"context={STATUS}", "-f", f"description={text}", "-f", f"target_url={os.environ['GATE_RUN_URL']}")
    return 0


# ---- what was merged

def merge_problems(rules, last: str, commit: str) -> list:
    """Why the commits on main since [last] can't be released: each must be a pull request that passed the gate. It counts from the
    first commit after the one that brought the gate, and stays so if a later one removes it."""
    problems, gated = [], bool(git("rev-list", "-1", last, "--", GATE).strip())
    for sha in reversed(git("rev-list", "--first-parent", f"{last}..{commit}").decode().split()):
        gated = gated or GATE in tree(f"{sha}^1")
        if not gated:
            continue
        merged = [p for p in api(f"repos/{rules.REPO}/commits/{sha}/pulls") if p["merge_commit_sha"] == sha and p["merged_at"] and p["base"]["ref"] == "main"]
        if len(merged) != 1:
            problems.append(f"{sha[:9]} reached main without a pull request")
            continue
        head, number = merged[0]["head"]["sha"], merged[0]["number"]
        git("fetch", "-q", "origin", f"refs/pull/{number}/head")
        if git("rev-parse", f"{sha}^{{tree}}") != git("rev-parse", f"{head}^{{tree}}"):
            problems.append(f"what #{number} merged isn't what was tested")
        # What a run that was under way during the merge said afterwards is about a pull request that no longer exists.
        said = [s for s in verdicts(rules.REPO, head) if s["created_at"] <= merged[0]["merged_at"]]
        if not said or said[0]["state"] != "success":
            problems.append(f"#{number} merged without passing {STATUS}")
        problems += [f"#{number}: {p}" for p in ci_problems([c for c in check_runs(rules.REPO, head) if c["completed_at"] and c["completed_at"] <= merged[0]["merged_at"]],
                                                                rules.CI_CHECKS, head)]
    return problems
