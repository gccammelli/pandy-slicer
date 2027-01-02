"""The shared part must refuse whenever something is missing: one complete case, then each piece taken away or spoiled."""
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import core  # noqa: E402
import gate  # noqa: E402
import reviewing  # noqa: E402

HEAD, OLD = "a" * 40, "b" * 40
RULES = types.SimpleNamespace(REPO="o/r", CI_CHECKS=("tests",), NOT_IN_APP=("docs/*", "*.md"), VERSION_FILE="version.txt", VERSION_LINES=(r"(?m)^(code = )\d+$",),
                              BESIDE_VERSION=("notes/*",), MAKERS={"phone": ("test.py",)}, engine_problems=lambda pr, need, found: [])
PR = {"head": {"sha": HEAD, "repo": {"full_name": "o/r"}}, "base": {"ref": "main", "repo": {"full_name": "o/r"}}, "user": {"login": core.MAINTAINER}, "labels": [], "draft": False}
TESTS = {"name": "tests", "app": {"id": core.ACTIONS_APP, "slug": "github-actions"}, "head_sha": HEAD, "started_at": "1", "completed_at": "1", "status": "completed", "conclusion": "success"}
CHECK = {"name": "CodeRabbit", "app": {"id": 1, "slug": "coderabbitai"}, "head_sha": HEAD, "started_at": "1", "status": "completed",
         "conclusion": "success", "output": {"summary": "Result: Success - Review completed"}}
RABBIT = {"id": 1, "created_at": "1", "user": {"login": "coderabbitai[bot]"}, "body": f'<!-- final_review_risk_coverage:{{"coveredCommitId":"{HEAD}","kind":"reviewed"}} -->'}
APPROVAL = {"user": {"login": core.MAINTAINER}, "state": "APPROVED", "commit_id": HEAD}
NEED = {"checks": ["tests"], "reviews": True}


def review(model, passed=True, commit=HEAD, said="1", judged=()):
    return {"kind": "review", "commit": commit, "app": "app", "model": model, "passed": passed, "transcript_sha256": said, "judged": list(judged)}


GOOD = [review("one"), review("two")]


def comment(record, i, author=core.MAINTAINER):
    return {"id": i, "created_at": f"{i:03}", "user": {"login": author}, "body": f"{core.MARKER}\n```json\n{json.dumps(record)}\n```"}


def judge(found=GOOD, need=NEED, pr=PR, checks=(TESTS, CHECK), others=(RABBIT,), author=core.MAINTAINER, reviews=(), behind=False, unresolved=0, rules=RULES):
    comments = [*others, *(comment(r, i + 2, author) for i, r in enumerate(found))]
    return core.judge(rules, pr, need, behind, unresolved, comments, list(checks), list(reviews))


class JudgeTest(unittest.TestCase):
    def test_complete_evidence_passes(self):
        self.assertEqual([], judge())

    def test_every_record_is_needed(self):
        for i in range(len(GOOD)):
            self.assertTrue(judge(GOOD[:i] + GOOD[i + 1:]))

    def test_an_old_branch_and_open_threads_are_refused(self):
        self.assertEqual(["the branch doesn't contain the newest main"], judge(behind=True))
        self.assertEqual(["1 review thread is still open"], judge(unresolved=1))
        self.assertEqual(["2 review threads are still open"], judge(unresolved=2))

    def test_every_check_of_the_repository_must_have_passed_on_this_commit(self):
        for spoiled in ((), ({**TESTS, "status": "in_progress", "conclusion": None},), ({**TESTS, "conclusion": "failure"},), ({**TESTS, "conclusion": "skipped"},),
                        ({**TESTS, "conclusion": "cancelled"},), ({**TESTS, "head_sha": OLD},), ({**TESTS, "app": {"id": 7, "slug": "other"}},),
                        (TESTS, {**TESTS, "started_at": "2", "conclusion": "failure"}), (TESTS, {**TESTS, "started_at": "2", "status": "queued", "conclusion": None})):
            with self.subTest(spoiled):
                self.assertEqual(1, len(judge(checks=(*spoiled, CHECK))))
        self.assertEqual([], judge(checks=({**TESTS, "conclusion": "failure"}, {**TESTS, "started_at": "2"}, CHECK)), "it was run again and passed")
        self.assertEqual(1, len(judge(need={**NEED, "checks": ["tests", "slice-orca"]})))

    def test_reviews_are_for_this_commit_by_two_models_with_nothing_open(self):
        self.assertTrue(judge([review("one"), review("one")]))
        self.assertTrue(judge([review("go/one"), review("zen/one-free")]), "one model from two providers")
        self.assertTrue(judge([review("one"), review("two", commit=OLD)]))
        self.assertTrue(judge([*GOOD, review("three", passed=False)]))
        self.assertTrue(judge([*GOOD, review("zen/three-free", passed=False), review("three")]), "asked again until it passed")
        self.assertTrue(judge([*GOOD, review("three", False), review("three", False, said="2"), review("three", judged=["2"])]))
        self.assertEqual([], judge([*GOOD, review("three", False), review("three", False, said="2"), review("three", judged=["1", "2"])]))
        self.assertEqual([], judge([*GOOD, review("three", passed=False, commit=OLD), review("three")]))
        self.assertTrue(judge([*GOOD, review("one", passed=False)]), "a later failure outweighs an earlier pass")
        self.assertTrue(judge([review("one"), {**review("two"), "transcript_sha256": None}]))

    def test_coderabbit_must_have_reviewed_this_commit(self):
        skipped = {**CHECK, "output": {"summary": "Result: Success - Review skipped"}}
        for checks in ((), ({**CHECK, "status": "in_progress"},), (skipped,), (CHECK, {**skipped, "started_at": "2"}), ({**CHECK, "output": {"summary": "Review rate limited"}},),
                       ({**CHECK, "conclusion": "neutral"},), ({**CHECK, "app": {"id": 1, "slug": "github-actions"}},), ({**CHECK, "head_sha": OLD},)):
            with self.subTest(checks):
                self.assertTrue(judge(checks=(TESTS, *checks)))
        self.assertTrue(judge(others=()))
        self.assertTrue(judge(others=({**RABBIT, "body": RABBIT["body"].replace(HEAD, OLD)},)))
        self.assertTrue(judge(others=({**RABBIT, "user": {"login": "someone"}},)))
        self.assertEqual([], judge(others=(), reviews=({"user": {"login": "coderabbitai[bot]"}, "commit_id": HEAD},)))

    def test_only_the_maintainers_records_count(self):
        self.assertTrue(judge(author="someone"))

    def test_a_damaged_record_refuses(self):
        record = comment(review("one"), 5)["body"]
        for body in (record + "\n" + record, "", "```json\n{\n```", "```json\n[]\n```", '```json\n{"kind": "review"}\n```'):
            with self.assertRaises(core.Refused):
                core.records([{**comment({}, 5), "body": core.MARKER + "\n" + body}])

    def test_outside_work_and_drafts_need_the_maintainer(self):
        for change in ({"user": {"login": "someone"}}, {"user": {"login": "dependabot[bot]"}}, {"head": {"sha": HEAD, "repo": {"full_name": "x/r"}}}, {"head": {"sha": HEAD, "repo": None}}):
            pr = {**PR, **change}
            self.assertTrue(judge(pr=pr))
            self.assertTrue(judge(pr={**pr, "labels": [{"name": "first-party-maintenance"}]}))
            self.assertEqual([], judge(pr=pr, reviews=[APPROVAL]))
            for spoiled in ([{**APPROVAL, "commit_id": OLD}], [{**APPROVAL, "user": {"login": "someone"}}], [APPROVAL, {**APPROVAL, "state": "CHANGES_REQUESTED"}],
                            [APPROVAL, {**APPROVAL, "state": "DISMISSED"}], [{**APPROVAL, "state": "COMMENTED"}]):
                self.assertTrue(judge(pr=pr, reviews=spoiled))
        self.assertTrue(judge(pr={**PR, "draft": True}))
        self.assertTrue(judge(pr={**PR, "labels": [{"name": core.WAITS}]}))

    def test_a_version_bump_needs_no_reviews_but_everything_else(self):
        bump = {**NEED, "reviews": False}
        self.assertEqual([], judge([], bump, checks=(TESTS,), others=()))
        self.assertTrue(judge([], bump, checks=(), others=()))
        self.assertTrue(judge([], bump, checks=(TESTS,), others=(), pr={**PR, "user": {"login": "someone"}}))

    def test_the_repositorys_own_problems_count(self):
        rules = types.SimpleNamespace(**{**vars(RULES), "engine_problems": lambda pr, need, found: [f"{len(found)} records"]})
        self.assertEqual(["2 records"], judge(rules=rules))


class VerdictTest(unittest.TestCase):
    def run_main(self, state="open", base="main", outcome=(HEAD, {}, []), said=()):
        posted = []

        def api(path, *args):
            if "/statuses/" in path:
                posted.append(dict(a.split("=", 1) for a in args if a != "-f"))
            return {"state": state, "base": {"ref": base}, "head": {"sha": HEAD}}

        with mock.patch.dict(os.environ, GITHUB_REPOSITORY="o/r", GATE_POST="1", GATE_RUN_URL="u"), mock.patch.object(sys, "argv", ["gate.py", "5"]), \
                mock.patch.multiple(core, api=api, pages=lambda *_: list(said), evaluate=mock.Mock(**({"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}))), \
                mock.patch("builtins.print"):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            self.assertEqual(0, core.main(RULES), "an unmet rule never fails the run")
        return posted

    def test_only_open_pull_requests_into_main_get_one(self):
        self.assertEqual(["success"], [p["state"] for p in self.run_main()])
        self.assertEqual([], self.run_main(state="closed") + self.run_main(base="other"))

    def test_anything_missing_or_unreadable_is_a_failure(self):
        self.assertEqual({"state": "failure", "context": "merge-gate", "description": "2 missing: a", "target_url": "u"}, self.run_main(outcome=(HEAD, {}, ["a", "b"]))[0])
        for error in (core.Refused("no"), KeyError("x"), TypeError(), AttributeError(), ValueError(), IndexError(), SyntaxError("x"), core.tokenize.TokenError("x"), RecursionError()):
            self.assertEqual(["failure"], [p["state"] for p in self.run_main(outcome=error)])

    def test_the_same_verdict_is_not_posted_twice(self):
        old = {"context": "merge-gate", "state": "failure", "description": "1 missing: a", "creator": {"login": "github-actions[bot]"}}
        for said, posts in (([old], 0), ([{**old, "description": "1 missing: b"}, old], 1), ([{**old, "state": "success"}, old], 1), ([{**old, "creator": {"login": "someone"}}], 1), ([{**old, "context": "x"}], 1)):
            with self.subTest(said):
                self.assertEqual(posts, len(self.run_main(outcome=(HEAD, {}, ["a"]), said=said)))

    def test_two_pull_requests_with_one_commit_get_no_success(self):
        for number, sha, refused in ((5, HEAD, False), (6, OLD, False), (6, HEAD, True)):
            with self.subTest(number, sha=sha), mock.patch.multiple(core, api=lambda _: PR, pages=lambda *_: [{"number": number, "head": {"sha": sha}}],
                                                                    git=mock.Mock(side_effect=ValueError("went on"))), self.assertRaises(core.Refused if refused else ValueError):
                core.evaluate(RULES, "o/r", 5)

    def test_threads_are_counted_on_every_page(self):
        def page(states, after):
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"isResolved": s} for s in states], "pageInfo": {"hasNextPage": bool(after), "endCursor": after}}}}}}

        with mock.patch.object(core, "api", side_effect=[page([True, False], "c"), page([None, False], None)]) as api:
            self.assertEqual(3, core.unresolved_threads("o/r", 5))
        self.assertIn("after=c", api.call_args_list[1].args)
        with mock.patch.object(core, "api", return_value={"data": {"repository": {"pullRequest": None}}}), self.assertRaises(TypeError):
            core.unresolved_threads("o/r", 5)


class RepositoryTest(unittest.TestCase):
    """What changed, and what was merged, on a small repository."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        subprocess.run(["git", "init", "-q", "-b", "main", "."], check=True)
        self.base = self.commit({"version.txt": "code = 1\nmin = 26\n", "app/a": "1", "docs/a": "1", "notes/1": "1"})

    def commit(self, files):
        for path, text in files.items():
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).unlink() if text is None else Path(path).write_text(text)
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x", "--allow-empty"], check=True)
        return core.git("rev-parse", "HEAD").decode().strip()

    def test_what_a_change_is(self):
        def of(files):
            _, app, bump = core.changes(RULES, self.base, self.commit(files))
            self.base = core.git("rev-parse", "HEAD").decode().strip()
            return sorted(app), bump

        self.assertEqual(([], True), of({"version.txt": "code = 2\nmin = 26\n"}))
        self.assertEqual((["version.txt"], False), of({"version.txt": "code = 3\nmin = 21\n"}))
        self.assertEqual(([], False), of({"docs/a": "2"}))
        self.assertEqual((["something.new"], False), of({"something.new": "x"}), "unknown files count as the app's")
        self.assertEqual((["something.new"], False), of({"something.new": None}))
        self.assertEqual(([], False), of({"version.txt": "code = 4\nmin = 21\n", "docs/a": "3"}))
        self.assertEqual((["app/a"], False), of({"version.txt": "code = 5\nmin = 21\n", "app/a": "2"}))
        self.assertEqual((["notes/2"], False), of({"notes/2": "new in 6", "version.txt": "code = 6\nmin = 21\n"}), "beside the version, but part of the app here")
        Path("version.txt").chmod(0o755)
        self.assertFalse(of({"version.txt": "code = 7\nmin = 21\n"})[1])

    def test_without_the_version_file_nothing_is_decided(self):
        with self.assertRaises(core.Refused):
            core.changes(RULES, self.base, self.commit({"version.txt": None}))

    def test_a_record_names_the_code_that_made_it(self):
        def made(text):
            return core.maker(RULES, "phone", lambda _: text)

        self.assertEqual(made("x = 1\n"), made('"""About."""\n# why\nx  =  1\n'))
        self.assertNotEqual(made("x = 1\n"), made("x = 2\n"))

    def released(self, statuses=None, checks=None, pulls=None, head=None):
        """merge_problems() for one pull request merged after the gate came; [statuses] and [checks] of its newest commit."""
        gated = self.commit({core.GATE: "gate"})
        merged = self.commit({"app/a": "2"})
        pull = {"number": 7, "merge_commit_sha": merged, "merged_at": "2026-01-02", "base": {"ref": "main"}, "head": {"sha": head or merged}}
        good = {"context": "merge-gate", "state": "success", "created_at": "2026-01-01", "creator": {"login": "github-actions[bot]"}}
        run = {**TESTS, "head_sha": head or merged, "started_at": "2026-01-01", "completed_at": "2026-01-01"}
        answers = {"statuses": [good] if statuses is None else [{**good, **s} for s in statuses], "check-runs": [run] if checks is None else [{**run, **c} for c in checks]}
        real = core.git
        with mock.patch.multiple(core, api=lambda path: [pull] if pulls is None and merged in path else pulls or [], pages=lambda path, *_: answers[path.rsplit("/", 1)[1].removesuffix("?filter=all")],
                                 git=lambda *a: b"" if a[0] == "fetch" else real(*a)):
            return core.merge_problems(RULES, self.base, merged), gated

    def test_only_what_passed_the_gate_is_released(self):
        self.assertEqual([], self.released()[0], "the commit that brings the gate is the start")

    def test_a_merge_without_a_passed_gate_is_not(self):
        for change in ({"statuses": []}, {"statuses": [{"state": "failure"}]}, {"statuses": [{"state": "failure"}, {}]}, {"statuses": [{"creator": {"login": "someone"}}]},
                       {"statuses": [{"context": "other"}]}, {"statuses": [{"created_at": "2026-01-03"}]}, {"checks": []}, {"checks": [{"conclusion": "failure"}]}, {"checks": [{"completed_at": "2026-01-03"}]}, {"checks": [{"completed_at": None}]}, {"pulls": []}):
            with self.subTest(change):
                self.setUp()
                self.assertEqual(1, len(self.released(**change)[0]))

    def test_a_verdict_after_the_merge_changes_nothing(self):
        self.assertEqual([], self.released(statuses=[{"state": "failure", "created_at": "2026-01-03"}, {}])[0])

    def test_a_check_that_was_run_again_after_the_merge_changes_nothing(self):
        self.assertEqual([], self.released(checks=[{}, {"conclusion": "failure", "started_at": "2026-01-03", "completed_at": "2026-01-04"}])[0])
        with mock.patch.object(core, "api", return_value={"check_runs": []}) as api:
            core.check_runs("o/r", "c")
        self.assertIn("filter=all", api.call_args.args[0], "GitHub would hide the run from before the merge")

    def test_what_was_merged_must_be_what_was_tested(self):
        self.assertEqual(1, len(self.released(head=self.base)[0]))

    def test_removing_the_gate_does_not_end_it(self):
        start = self.commit({core.GATE: "gate"})
        self.commit({core.GATE: None})
        last = self.commit({"app/a": "3"})
        with mock.patch.object(core, "api", return_value=[]):
            self.assertEqual(2, len(core.merge_problems(RULES, start, last)))
            self.assertEqual(1, len(core.merge_problems(RULES, last, self.commit({"app/a": "4"}))), "nor in the releases after that one")

    def copied(self):
        with tempfile.TemporaryDirectory() as out:
            reviewing.copy_for_review(Path(out))
            return {str(p.relative_to(out)): p.read_text() for p in Path(out).rglob("*") if p.is_file()}

    def test_a_change_cannot_hide_itself_from_the_reviewers(self):
        head = self.commit({".gitattributes": "app/a -diff export-ignore\ndocs/a export-subst\n", "app/a": "look at me", "docs/a": "$Format:%an$"})
        self.assertIn(b"+look at me", reviewing.whole_diff(self.base, head))
        self.assertEqual(("look at me", "$Format:%an$"), (self.copied()["app/a"], self.copied()["docs/a"]))

    def test_any_link_is_refused(self):
        for name, out in (("app/link", "a"), ("app/link", "../.."), ("app/link", "/etc"), ("app/CLAUDE.md", "a")):
            os.symlink(out, name)
            self.commit({})
            with self.subTest(name, out=out), self.assertRaisesRegex(SystemExit, name):
                self.copied()
            os.remove(name)

    def test_a_zero_byte_cannot_hide_a_change(self):
        picture = self.commit({"docs/x.png": "\0"})
        self.assertIn(b"Binary files", reviewing.whole_diff(self.base, picture))
        head = self.commit({"app/a": "look at me\0"})
        with self.assertRaisesRegex(SystemExit, "app/a"):
            reviewing.whole_diff(picture, head)
        with self.assertRaisesRegex(SystemExit, "app/a"):
            reviewing.whole_diff(head, self.commit({"app/a": None}))

    def test_files_that_instruct_agents_stay_out_of_the_copy(self):
        self.commit({name: "x" for name in ("AGENTS.md", "a/CLAUDE.md", ".claude/x.json", "opencode.json", "a/b.py")})
        self.assertEqual({"a/b.py", "app/a", "docs/a", "notes/1", "version.txt"}, self.copied().keys())

    def test_a_path_that_leads_out_is_refused(self):
        with mock.patch.object(gate, "tree", return_value={"../x": core.tree("HEAD")["app/a"]}), self.assertRaisesRegex(SystemExit, "leads out"):
            self.copied()


class ReadyTest(unittest.TestCase):
    """evidence.py ready: a line for each condition, and no yes that judge() would refuse."""

    def report(self, commit=HEAD, required=("tests",), statuses=(), engines=(), **change):
        said = {"pr": {**PR, "state": "open"}, "need": NEED, "behind": False, "unresolved": 0, "checks": [TESTS, CHECK], "reviews": [],
                "comments": [RABBIT, *(comment(r, i + 2) for i, r in enumerate(GOOD))], **change}
        rules = types.SimpleNamespace(**{**vars(RULES), "engine_report": lambda said, found: list(engines), "engine_problems": lambda *_: [p for e in engines for p in e[1]]})
        return core.report(rules, said, commit, list(required), list(statuses))

    def refused(self, **change):
        return [text for ok, text in self.report(**change) if not ok]

    def test_everything_there_is_a_yes_on_every_line(self):
        lines = self.report(engines=[("OrcaSlicer", [], "passed: plate")])
        self.assertTrue(all(ok for ok, _ in lines), lines)
        for part in (HEAD, "check tests: success", "passed by one, two", "CodeRabbit: completed", "OrcaSlicer: passed: plate", "threads: none open", "pull request: open"):
            self.assertEqual(1, sum(part in text for _, text in lines), part)

    def test_each_missing_piece_has_its_line(self):
        skipped = {**CHECK, "output": {"summary": "Review skipped: rate limited"}}
        for part, change in {"commit:": {"commit": OLD}, "check tests:": {"checks": [CHECK]}, "model reviews:": {"comments": [RABBIT]}, "CodeRabbit:": {"checks": [TESTS, skipped]},
                             "2 still open": {"unresolved": 2}, "newest main": {"behind": True}, "draft": {"pr": {**PR, "state": "open", "draft": True}},
                             "isn't open": {"pr": {**PR, "state": "closed"}}, "OrcaSlicer: plate failed": {"engines": [("OrcaSlicer", ["plate failed"], "")]},
                             "required check other:": {"required": ["other"]}, "required check merge-gate:": {"required": ["merge-gate"], "statuses": [{"context": "merge-gate", "state": "failure", "created_at": "1"}]}}.items():
            with self.subTest(part):
                refused = self.refused(**change)
                self.assertEqual(1, len(refused), refused)
                self.assertIn(part, refused[0])

    def test_what_has_no_line_of_its_own_is_refused_as_well(self):
        pr = {**PR, "state": "open", "user": {"login": "someone"}}
        self.assertIn("approving review", self.refused(pr=pr)[0])


class ReviewTest(unittest.TestCase):
    def test_a_verdict_is_one_line_with_the_right_name(self):
        good = 'VERDICT-n1 {"findings": []}'
        self.assertEqual([], reviewing.verdict(f"I looked.\n\x1b[1m{good}\x1b[0m\n", "n1"))
        for text in ("", "Looks good to me", good.replace("n1", "n2"), good + "\n" + good, 'VERDICT-n1 {"findings": "none"}', "VERDICT-n1 {}",
                     'VERDICT-n1 {"findings": [{"problem": "x"}]}', 'VERDICT-n1 {"findings": [{"must_fix": false}]}', "VERDICT-n1 {broken}"):
            with self.subTest(text), self.assertRaises((ValueError, KeyError, TypeError)):
                reviewing.verdict(text, "n1")

    def ask(self, before=(), answers=None, said='VERDICT-n {"findings": []}'):
        """reviewing.review() with one model and everything around it replaced: the prompt and what was posted."""
        prompts, posted = [], []

        def ask(model, prompt, diff, transcript):
            prompts.append(prompt)
            transcript.write_text(said)
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "answers").write_text(answers or "")
            with mock.patch.multiple(reviewing, ask=ask, STATE=Path(tmp), checkout_of=lambda _: PR, clean_head=lambda: HEAD, post=lambda _, record, *__: posted.append(record)), \
                    mock.patch.object(reviewing.secrets, "token_hex", return_value="n"), \
                    mock.patch.multiple(gate, git=lambda *a: b"", app_digest=lambda _: "app", pages=lambda *_: [comment(r, i) for i, r in enumerate(before)]), mock.patch("builtins.print"):
                reviewing.review(types.SimpleNamespace(number=5, model=["go/one"], answers=str(Path(tmp, "answers")) if answers else None))
        return prompts[0], posted

    def test_a_review_is_recorded_for_the_commit(self):
        prompt, (record,) = self.ask()
        self.assertEqual((True, HEAD, "go/one", []), (record["passed"], record["commit"], record["model"], record["judged"]))
        self.assertIn(gate.SUBJECT, prompt)
        self.assertFalse(self.ask(said='VERDICT-n {"findings": [{"file": "a", "problem": "b", "must_fix": true}]}')[1][0]["passed"])

    def test_a_reviewer_that_is_asked_again_gets_its_findings_back(self):
        failed = {**review("one", False, said="s1"), "findings": [{"file": "a.py", "problem": "it `breaks`", "must_fix": True}]}
        with self.assertRaises(SystemExit):
            self.ask([failed])
        prompt, (record,) = self.ask([failed], "it doesn't: measured")
        self.assertIn("- a.py: it 'breaks'", prompt)
        self.assertIn("it doesn't: measured", prompt)
        self.assertEqual(["s1"], record["judged"])

    def test_no_verdict_is_no_review(self):
        with self.assertRaises(SystemExit):
            self.ask(said="fine")

    def test_reviewers_can_only_read_and_run_apart(self):
        calls = []

        def opencode(*command, **kw):
            calls.append((command, kw["env"]))
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(reviewing, copy_for_review=lambda copy: copy.mkdir(), run=opencode):
            self.assertEqual(0, reviewing.ask(reviewing.MODELS[0], "p", b"d", Path(tmp, "said.txt")))
        ((command, env),) = calls
        self.assertIn("--standalone", command)
        self.assertEqual("deny", json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]["*"])

    def test_comments_name_no_folder_or_private_term(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(reviewing, ROOT=Path("/home/someone/repo"), PRIVATE_TERMS=Path(tmp) / "terms"), \
                mock.patch.object(Path, "home", return_value=Path("/home/someone")):
            self.assertEqual("see app/A.kt and ~/x", reviewing.public("see /home/someone/repo/app/A.kt and /home/someone/x"))
            reviewing.PRIVATE_TERMS.write_text("# people\n\\bsecretname\\b\n")
            with self.assertRaises(SystemExit):
                reviewing.public("by SecretName")

    def test_a_record_of_a_test_names_the_code_that_made_it(self):
        code = "x = 1\n"
        with mock.patch.multiple(gate, MAKERS={"phone": ("made.py",)}, app_digest=lambda _: "app"), mock.patch.object(reviewing, "clean_head", return_value=HEAD), mock.patch.object(Path, "read_text", return_value=code):
            record = reviewing.new_record("phone", PR)
        self.assertEqual(core.maker(RULES, "phone", lambda _: code), record["made_by"])

    def test_a_record_is_about_the_commit_that_was_allowed(self):
        with mock.patch.object(gate, "app_digest", side_effect=lambda head: f"app of {head}"), mock.patch.object(reviewing, "clean_head", side_effect=["a", "b", "b"]), mock.patch.object(subprocess, "run") as sent:
            record = reviewing.new_record("review", {"head": {"sha": "a"}})
            self.assertEqual(("a", "app of a"), (record["commit"], record["app"]))
            with self.assertRaises(SystemExit):
                reviewing.post(1, record, "switched meanwhile")
            sent.assert_not_called()
            with self.assertRaises(SystemExit):
                reviewing.new_record("review", {"head": {"sha": "a"}})


class WorkflowTest(unittest.TestCase):
    WORKFLOWS = HERE.parents[1] / ".github/workflows"

    def test_every_pull_request_concerned_is_judged(self):
        """The step itself, with a gh that answers from a list and the real jq."""
        step = (self.WORKFLOWS / "merge-gate.yml").read_text().split("        run: |\n", 1)[1].split("\n\n  evaluate:")[0]
        step = "\n".join(line[10:] for line in step.splitlines())
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        pulls = [{"number": n, "head": {"sha": h}, "merge_commit_sha": m, "base": {"ref": into}} for n, h, m, into in ((1, a, b, "main"), (2, a, None, "main"), (3, c, None, "other"))]
        with tempfile.TemporaryDirectory() as tmp:
            for page, pull in enumerate(pulls):
                Path(tmp, f"page{page}.json").write_text(json.dumps([pull]))
            # One pull request a page, and only the first one unless it is told to go on.
            Path(tmp, "gh").write_text(f'#!/bin/bash\n[[ " $* " == *" --paginate "* ]] && pages=("{tmp}"/page*.json) || pages=("{tmp}/page0.json")\nexec jq -c "${{@: -1}}" "${{pages[@]}}"\n')
            Path(tmp, "gh").chmod(0o755)
            for number, sha, everything, found in (("", a, "", [1, 2]), ("", b, "", [1]), ("", c, "", [3]), ("", "d" * 40, "", []), ("3", "", "", [3]), ("9", "", "", [9]), ("", "", "yes", [1, 2])):
                with self.subTest(number, sha=sha[:1], everything=everything):
                    out = Path(tmp, "out")
                    out.write_text("")
                    subprocess.run(["bash", "-c", step], check=True, env={"PATH": f"{tmp}:/usr/bin:/bin", "NUMBER": number, "SHA": sha, "ALL": everything, "GITHUB_REPOSITORY": "o/r", "GITHUB_OUTPUT": str(out)})
                    self.assertEqual(found, json.loads(out.read_text().removeprefix("numbers=")))

    def test_what_happens_to_a_pull_request_reaches_the_gate_without_rights(self):
        gate_yml, noted = (self.WORKFLOWS / "merge-gate.yml").read_text(), (self.WORKFLOWS / "review-changed.yml").read_text()
        self.assertIn("name: Review changed\n", noted)
        self.assertIn("workflows: [Review changed, ", gate_yml)
        self.assertNotRegex(gate_yml, r"(?m)^  pull_request")  # it has the right to post the verdict, so it runs main's copy only
        self.assertIn("ref: main\n", gate_yml)
        for event in ("opened", "synchronize", "ready_for_review", "converted_to_draft", "labeled", "unlabeled", "edited", "submitted", "dismissed"):
            self.assertRegex(noted, rf"\b{event}\b")
        self.assertIn("\npermissions: {}\n", noted)
        self.assertNotIn("uses:", noted)


if __name__ == "__main__":
    unittest.main()
