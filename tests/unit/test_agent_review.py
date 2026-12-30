"""Agent review: a second agent reviews a started card's work, then the card's agent answers."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from herdboard import activity, agent_review, attachments, costs, pi_extensions, prompts, review, sandbox, start
from support.herdboard_agent_review import NO_FINDINGS, ReviewerHerdr, findings_text
from support.herdboard_cli import CliTestCase
from support.herdboard_costs import before, cost_agent, mark_captures
from support.herdboard_merge import MergeTestCase


class AgentReviewTestCase(MergeTestCase):
    def setUp(self):
        super().setUp()
        self.fake.__class__ = ReviewerHerdr
        ReviewerHerdr.__init__(self.fake, self.root)
        self.workers = []
        self.enterContext(
            patch.object(agent_review, "start_worker", lambda arguments, log: self.workers.append((arguments, log)))
        )
        self.enterContext(patch.object(agent_review, "POLL_SECONDS", 0))
        self.reviewer = agent_review.AgentReviewer(self.store, self.repo)

    def request(self, **options):
        result = self.reviewer.request(self.card.ref, **options)
        self.fake.review_folder = self.folder = Path(result["folder"])
        return result

    def reviewer_start(self):
        return next(c for c in self.calls("agent", "start") if c[2].endswith("-review"))

    def wait(self):
        self.errors = io.StringIO()
        with contextlib.redirect_stderr(self.errors):
            return agent_review.wait(self.store, self.card.ref, self.folder)


class ReadChangeTests(unittest.TestCase):
    """read_change reads the worktree; it must not write the index that the card agent's `git add` needs."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "first")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def test_read_change_does_not_write_the_index(self):
        # Git skips the opportunistic index write for a repository with a handful of files,
        # so track enough files for a plain `git diff` to write the refreshed index.
        for number in range(30):
            (self.repo / f"f{number}.txt").write_text(f"{number}\n")
        self.git("checkout", "-q", "-b", "feat")
        self.git("add", "-A")
        self.git("commit", "-qm", "many")
        os.utime(self.repo / "a.txt", (1, 1))
        before = os.stat(self.repo / ".git" / "index").st_mtime_ns
        branch_diff, uncommitted, untracked, head = agent_review.read_change(self.repo, "main")
        self.assertTrue(branch_diff)
        self.assertEqual(uncommitted, "")
        self.assertEqual(untracked, [])
        self.assertEqual(before, os.stat(self.repo / ".git" / "index").st_mtime_ns)

    def test_read_change_reports_a_rename_as_one_change(self):
        # -M finds the rename, as the porcelain diff did, so the reviewer sees one change, not two.
        (self.repo / "f.txt").write_text("same text\n")
        self.git("add", "f.txt")
        self.git("commit", "-qm", "add f")
        self.git("mv", "f.txt", "g.txt")
        _, uncommitted, _, _ = agent_review.read_change(self.repo, "main")
        self.assertIn("rename from f.txt", uncommitted)
        self.assertIn("rename to g.txt", uncommitted)
        self.assertNotIn("deleted file mode", uncommitted)

    def test_read_change_applies_the_textconv_filters(self):
        # --textconv keeps uncommitted.patch in the format of branch.patch, which a porcelain
        # diff wrote with its filters on. Without it, plumbing shows the raw file instead.
        self.git("config", "diff.upper.textconv", "tr a-z A-Z <")
        (self.repo / "doc.txt").write_text("alpha beta\n")
        (self.repo / ".gitattributes").write_text("doc.txt diff=upper\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "attributes")
        (self.repo / "doc.txt").write_text("alpha gamma\n")
        _, uncommitted, _, _ = agent_review.read_change(self.repo, "main")
        self.assertIn("-ALPHA BETA", uncommitted)
        self.assertIn("+ALPHA GAMMA", uncommitted)


class WorkerTests(CliTestCase):
    def test_detached_worker_uses_the_callers_package_from_an_unrelated_directory(self):
        self.config.write_text(f'todos_dir = "{self.todos}"\ntag_style = "outline"\n')
        folder = self.plain / "review"
        folder.mkdir()
        stale = self.plain / "stale"
        package = stale / "herdboard"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text('raise SystemExit("tag_style must be round or block")\n')
        captured = {}

        def launch(argv, **options):
            captured.update(argv=argv, options=options)
            return MagicMock(pid=4321)

        with (
            patch.dict(os.environ, {"PYTHONPATH": str(stale)}),
            patch.object(agent_review.subprocess, "Popen", side_effect=launch),
        ):
            pid = agent_review.start_worker(
                ["--config", str(self.config), "review-wait", "t123", "--folder", str(folder)], folder / "worker.log"
            )
        # The caller can record the worker's process ID at once.
        self.assertEqual(pid, 4321)
        environment = captured["options"]["env"]
        self.assertEqual(environment["PYTHONPATH"].split(os.pathsep)[1:], [str(stale)])
        result = subprocess.run(
            [sys.executable, "-c", "import herdboard; print(herdboard.__file__)"],
            cwd=self.plain,
            env=environment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            Path(result.stdout.strip()).resolve(), Path(agent_review.__file__).with_name("__init__.py").resolve()
        )
        result = subprocess.run(captured["argv"], cwd=self.plain, env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read the agent review", result.stderr)
        self.assertNotIn("tag_style must be", result.stderr)


class RequestTests(AgentReviewTestCase):
    def test_codex_reviewer_gets_the_sandbox_profile_then_its_model(self):
        folder = Path("/reviews/r1")
        args = agent_review.reviewer_arguments("codex", "task", folder, Path("/repo"), "gpt-6.1", "ultra")
        options = sandbox.codex_reviewer_options("hb-review", folder, hunk=False)
        self.assertEqual(args, [*options, "--model", "gpt-6.1", "-c", 'model_reasoning_effort="ultra"', "task"])
        self.assertNotIn("on-request", args)
        self.assertEqual(agent_review.REVIEWERS, {"claude": "pi", "pi": "codex", "codex": "claude"})

    def test_every_reviewer_gets_the_sandbox_with_its_folder_and_repository(self):
        folder, repo = Path("/reviews/r1"), Path("/repo")
        for browser in (False, True):
            with self.subTest(browser=browser):
                args = agent_review.reviewer_arguments("claude", "task", folder, repo, None, None, browser=browser)
                self.assertEqual(
                    args,
                    [
                        "task",
                        *sandbox.claude_reviewer_options(folder, repo, browser, hunk=False),
                        *sandbox.claude_reviewer_tools(folder),
                    ],
                )
                args = agent_review.reviewer_arguments("pi", "task", folder, repo, None, None, browser=browser)
                self.assertEqual(args, [*sandbox.pi_reviewer_options(folder, repo, browser, hunk=False), "--", "task"])

    def test_request_replaces_non_object_agent_review(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        records = self.records()
        records[self.card.ref]["agent_review"] = "oops"
        start._write(start.state_dir() / "starts.json", records)
        self.request(reviewer="pi")
        self.assertEqual(self.records()[self.card.ref]["agent_review"]["kind"], "pi")

    def test_the_codex_reviewer_is_asked_to_use_the_browser(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="codex")
        self.assertIn("terminal-browser open --no-merge --split right", (self.folder / "request.md").read_text())

    def test_codex_reviewer_uses_valid_config_thinking(self):
        self.config.start_thinking = "high"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="codex")
        self.assertIn('model_reasoning_effort="high"', self.reviewer_start())

    def test_codex_reviewer_keeps_explicit_thinking(self):
        self.config.start_thinking = "high"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="codex", thinking="low")
        args = self.reviewer_start()
        self.assertIn('model_reasoning_effort="low"', args)
        self.assertNotIn('model_reasoning_effort="high"', args)

    def test_codex_reviewer_drops_invalid_config_thinking(self):
        self.config.start_thinking = "off"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="codex")
        self.assertFalse(any("model_reasoning_effort=" in arg for arg in self.reviewer_start()))

    def test_all_review_prompts_prohibit_project_shell_execution(self):
        record = {"ref": self.card.ref, "worktree_path": str(self.repo), "branch": "test"}
        for browser in (False, True):
            texts = (
                agent_review.request_text(self.card, record, "main", self.root, [], browser=browser),
                agent_review.repoless_request_text(self.card, record, self.root, [], browser=browser),
            )
            for index, text in enumerate(texts):
                with self.subTest(browser=browser, repoless=bool(index)):
                    self.assertIn("Do not run the project's code, tests or builds from the shell.", text)
                    self.assertIn("Do not start a server.", text)
                    self.assertIn("You may run any read-only command", text)
                    self.assertNotIn("Run no other command", text)
                    if browser:
                        self.assertLess(
                            text.index("Do not run the project's code"), text.index("terminal-browser open")
                        )
                    else:
                        self.assertNotIn("terminal-browser", text)

    def test_a_request_uses_the_board_focus_and_the_global_extra_and_logs_them(self):
        custom = self.root / "config" / "config.toml"
        (custom.parent / "prompts" / "review").mkdir(parents=True)
        (custom.parent / "prompts" / "review" / "extra.md").write_text("End each finding title with [custom].\n")
        board = self.store.show(self.card.ref).path / "prompts" / "review"
        board.mkdir(parents=True)
        (board / "focus.md").write_text("Review only for spelling mistakes in comments.\n")
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.reviewer = agent_review.AgentReviewer(self.store, self.repo, config_file=custom)
        self.request()
        text = (self.folder / "request.md").read_text()
        self.assertIn("Review only for spelling mistakes in comments.\nCheck that it does what the card asks.", text)
        self.assertNotIn(prompts.default_text("review/focus"), text)
        self.assertIn(
            "## Extra directions from the user\n\nEnd each finding title with [custom].\n\nWrite your findings", text
        )
        overrides = [line for line in self.log() if line.startswith("Prompt overrides")]
        self.assertEqual(overrides, ["Prompt overrides: review/extra (global), review/focus (board)"])

    def test_a_request_with_the_defaults_logs_no_prompt_overrides(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request()
        self.assertFalse(any(line.startswith("Prompt overrides") for line in self.log()))

    def test_a_request_with_a_focus_and_history_replaces_the_review_line(self):
        record = {"ref": self.card.ref, "worktree_path": str(self.repo), "branch": "test"}
        text = agent_review.request_text(
            self.card,
            record,
            "main",
            self.root,
            [],
            focus="Review this change for security only.",
            history="## Earlier rounds\n- round 1 answers",
        )
        self.assertIn("Review this change for security only.", text)
        self.assertNotIn(prompts.default_text("review/focus"), text)
        self.assertLess(text.index("## Earlier rounds"), text.index("Write your findings"))
        plain = agent_review.request_text(self.card, record, "main", self.root, [])
        self.assertIn(prompts.default_text("review/focus"), plain)
        self.assertNotIn("Earlier rounds", plain)

    def test_codex_reviewer_rejects_pi_only_thinking(self):
        self.started()
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref, reviewer="codex", thinking="off")
        self.assertEqual(raised.exception.code, "usage")

    def test_a_card_that_was_never_started_cannot_be_reviewed(self):
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref)
        self.assertEqual(raised.exception.code, "not_started")

    def test_a_branch_without_changes_has_nothing_to_review(self):
        self.started()
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref)
        self.assertEqual(raised.exception.code, "nothing_to_review")
        self.assertEqual(self.calls("pane", "split"), [])

    def test_the_request_holds_the_branch_and_uncommitted_changes(self):
        self.started()
        self.commit(self.worktree, "a.txt", "committed\n", "feat: a")
        (self.worktree / "b.txt").write_text("untracked\n")
        (self.worktree / "a.txt").write_text("changed\n")
        folder = Path(self.request()["folder"])
        self.assertIn("+committed", (folder / "branch.patch").read_text())
        self.assertIn("+changed", (folder / "uncommitted.patch").read_text())
        text = (folder / "request.md").read_text()
        for part in (
            "Fix login timeout",
            self.branch,
            self.main_branch(),
            str(self.worktree),
            "b.txt",
            str(folder / "findings.json"),
        ):
            self.assertIn(part, text)

    def test_a_change_to_a_file_that_is_not_utf8_is_reviewed_byte_for_byte(self):
        self.started()
        (self.worktree / "legacy.c").write_bytes(b"/* caf\xe9 */\n")
        self.git(self.worktree, "add", "legacy.c")
        self.git(self.worktree, "commit", "-qm", "feat: legacy")
        (self.worktree / "legacy.c").write_bytes(b"/* na\xefve */\n")
        folder = Path(self.request()["folder"])
        self.assertIn(b"+/* caf\xe9 */", (folder / "branch.patch").read_bytes())
        self.assertIn(b"+/* na\xefve */", (folder / "uncommitted.patch").read_bytes())

    def test_the_request_names_the_plan_and_the_other_attachments(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        for name in ("plan.md", "spec.md"):
            source = self.root / name
            source.write_text("# Doc\n")
            attachments.add(self.store, self.card.ref, source)
        text = (Path(self.request()["folder"]) / "request.md").read_text()
        folder = attachments.folder(self.store.config, self.card.ref)
        self.assertIn(f"Check that the change follows the plan that the user agreed on: `{folder / 'plan.md'}`", text)
        # A blank line ends the list, so the instructions do not join its last item.
        self.assertIn(f"- `{folder / 'spec.md'}`\n\nReview this change", text)

    def test_an_unreadable_attachment_folder_leaves_no_review_folder(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        with (
            patch.object(attachments, "listing", side_effect=attachments.IoError("cannot read")),
            self.assertRaises(attachments.IoError),
        ):
            self.reviewer.request(self.card.ref)
        reviews = start.state_dir() / "reviews"
        self.assertEqual(list(reviews.iterdir()) if reviews.exists() else [], [])
        self.assertEqual(self.calls("pane", "split"), [])

    def test_a_request_without_attachments_names_none(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        text = (Path(self.request()["folder"]) / "request.md").read_text()
        self.assertNotIn("plan that the user agreed on", text)
        self.assertNotIn("attachments", text)

    def test_codex_reviews_pi_in_a_split_next_to_the_card_agent(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        result = self.request()
        self.assertEqual(
            self.calls("pane", "split"),
            [["pane", "split", "w9:p1", "--direction", "right", "--cwd", str(self.worktree), "--no-focus"]],
        )
        start_call = self.reviewer_start()
        self.assertEqual(start_call[2], f"hb-{self.card.ref}-review")
        self.assertEqual(start_call[start_call.index("--kind") + 1], "codex")
        self.assertEqual(start_call[start_call.index("--pane") + 1], result["pane_id"])
        folder = Path(result["folder"])
        args = start_call[start_call.index("--") + 1 :]
        self.assertIn(str(folder / "request.md"), args[-1])
        self.assertEqual(args[:-1], sandbox.codex_reviewer_options("hb-review", folder, hunk=False))
        self.assertEqual(result["reviewer"], "codex")
        request = (folder / "request.md").read_text()
        self.assertIn("Herdboard automatically delivers", request)
        self.assertIn("You do not need to run a command or send a notification", request)
        self.assertIn("terminal-browser open", request)

    def test_the_request_separates_proof_concerns_and_limits(self):
        record = {"ref": self.card.ref, "worktree_path": str(self.repo), "branch": "test"}
        text = agent_review.request_text(self.card, record, "main", self.root, [])
        for part in (
            "A confirmed problem names its path and line and the observable failure or the concrete code path "
            "that shows it.",
            "You do not need to run the code to confirm a defect that the code itself shows.",
            "Put a concern that you cannot prove under questions.",
            "say exactly what you could not check under limits",
            "A limit is not a finding, and it is not a successful check.",
            f"Write your findings to `{self.root / 'findings.json'}` as one JSON object:",
            '"problems": [',
            '"questions": [',
            '"limits": [',
            "`severity` is high, medium or low.",
            "Use no other keys.",
        ):
            self.assertIn(part, text)
        self.assertNotIn("## Confirmed problems", text)
        self.assertNotIn("Do not report that you cannot run tests", text)

    def test_claude_reviewer_keeps_browser_support(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="claude")
        settings = json.loads(self.reviewer_start()[self.reviewer_start().index("--settings") + 1])
        self.assertEqual(settings["sandbox"]["excludedCommands"], ["terminal-browser *"])
        request = (self.folder / "request.md").read_text()
        self.assertIn("When the change has a page", request)
        self.assertIn("terminal-browser open --no-merge --split right", request)
        self.assertIn("terminal-browser action --browser <key> -- close", request)
        self.assertIn("Do not run `terminal-browser shutdown`", request)
        self.assertIn("stays listed", request)
        self.assertIn("Do not start a server.", request)

    def test_the_review_starts_in_the_background(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.fake.calls.clear()
        self.request()
        self.assertEqual(self.calls("workspace", "focus"), [])

    def test_a_closed_card_workspace_opens_in_the_background(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        for entry in self.fake.worktrees:
            entry["open_workspace_id"] = None
        self.fake.calls.clear()
        self.request()
        opened = self.calls("worktree", "open")
        self.assertEqual(len(opened), 1)
        self.assertIn("--no-focus", opened[0])
        self.assertNotIn("--focus", opened[0])

    def test_a_chosen_pi_reviewer_gets_its_model_and_thinking(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="pi", model="zai/glm-5.3", thinking="high")
        args = self.reviewer_start()
        args = args[args.index("--") + 1 :]
        options = sandbox.pi_reviewer_options(self.folder, self.worktree, browser=True, hunk=False)
        self.assertEqual(args[:-2], [*options, "--model", "zai/glm-5.3", "--thinking", "high"])
        self.assertEqual(args[-2], "--")

    def pi_warnings(self):
        return [c for c in self.fake.calls if c[:3] == ["notification", "show", "pi extensions missing"]]

    def test_a_pi_reviewer_without_the_extensions_runs_unsandboxed_and_warns(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        with patch.object(pi_extensions, "pi_flags", return_value=frozenset()) as flags:
            self.request(reviewer="pi")
        flags.assert_called_once_with()
        args = self.reviewer_start()
        for option in ("--sandbox", "--approval-mode"):
            self.assertNotIn(option, args)
        self.assertIn("--tools", args)
        [shown] = self.pi_warnings()
        self.assertIn("worker-sandbox", shown[-1])
        self.assertIn("the reviewer runs with no sandbox", shown[-1])
        self.assertIn(pi_extensions.EXTENSIONS_URL, shown[-1])
        logged = [e["message"] for e in activity.read(self.store.config, self.card.ref) if e["author"] == "herdboard"]
        self.assertTrue(any("the reviewer runs with no sandbox" in message for message in logged))

    def test_a_pi_reviewer_with_the_extensions_does_not_warn(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="pi")
        self.assertIn("--sandbox", self.reviewer_start())
        self.assertEqual(self.pi_warnings(), [])

    def test_claude_and_codex_reviewers_do_not_ask_pi(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        with patch.object(pi_extensions, "pi_flags") as flags:
            self.request(reviewer="claude")
        flags.assert_not_called()

    def test_a_claude_model_goes_before_the_allowed_tools(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="claude", model="sonnet")
        args = self.reviewer_start()
        args = args[args.index("--") + 1 :]
        self.assertEqual(args[1:2], ["--permission-mode"])
        self.assertLess(args.index("--model"), args.index("--allowedTools"))
        self.assertEqual(args[args.index("--model") + 1], "sonnet")

    def test_claude_takes_only_its_own_thinking_levels(self):
        self.started()
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref, reviewer="claude", thinking="off")
        self.assertEqual(raised.exception.code, "usage")

    def test_a_claude_effort_goes_before_the_allowed_tools(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="claude", model="sonnet", thinking="high")
        args = self.reviewer_start()
        args = args[args.index("--") + 1 :]
        self.assertEqual(args[1:3], ["--permission-mode", "dontAsk"])
        self.assertEqual(args[5:10], ["--model", "sonnet", "--effort", "high", "--allowedTools"])

    def started_with_model(self, model):
        result = self.starter.start(self.card.ref, agent="pi", model=model)
        self.worktree = Path(result["worktree_path"])
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")

    def reviewer_model(self):
        args = self.reviewer_start()
        return args[args.index("--model") + 1] if "--model" in args else None

    def test_a_reviewer_of_the_builders_kind_takes_the_paired_model(self):
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        self.started_with_model("deepseek-flash")
        result = self.request(reviewer="pi")
        self.assertEqual(self.reviewer_model(), "glm-flash")
        self.assertEqual(result["model"], "glm-flash")
        self.assertEqual(self.records()[self.card.ref]["agent_review"]["model"], "glm-flash")

    def test_a_pair_works_in_both_directions(self):
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        self.started_with_model("glm-flash")
        self.request(reviewer="pi")
        self.assertEqual(self.reviewer_model(), "deepseek-flash")

    def test_a_pi_card_started_without_a_model_pairs_pis_default_model(self):
        # pi runs its own default model, and the start record keeps no model name.
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        with patch.object(start, "pi_default_model", return_value="deepseek-flash"):
            self.started_with_model(None)
            self.assertIsNone(self.records()[self.card.ref]["model"])
            self.request(reviewer="pi")
        self.assertEqual(self.reviewer_model(), "glm-flash")

    def test_a_claude_card_started_without_a_model_does_not_pair_pis_default_model(self):
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        result = self.starter.start(self.card.ref, agent="claude")
        self.worktree = Path(result["worktree_path"])
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        with patch.object(start, "pi_default_model", return_value="deepseek-flash"):
            self.request(reviewer="claude")
        self.assertIsNone(self.reviewer_model())

    def test_a_named_reviewer_model_wins_over_the_pair(self):
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        self.started_with_model("deepseek-flash")
        self.request(reviewer="pi", model="zai/glm-5.3")
        self.assertEqual(self.reviewer_model(), "zai/glm-5.3")

    def test_a_reviewer_of_another_kind_ignores_the_pair(self):
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        self.started_with_model("deepseek-flash")
        result = self.request(reviewer="claude")
        self.assertIsNone(self.reviewer_model())
        self.assertIsNone(result["model"])

    def test_a_build_model_without_a_pair_keeps_the_default_model(self):
        self.store.config.review_pairs = {"other": "model"}
        self.store.config.start_agent = "pi"
        self.store.config.start_model = "start/one"
        self.started_with_model("deepseek-flash")
        self.request(reviewer="pi")
        self.assertEqual(self.reviewer_model(), "start/one")

    def test_the_paired_model_takes_its_own_saved_level(self):
        self.store.config.review_pairs = {"deepseek-flash": "glm-flash"}
        self.store.config.thinking = {"deepseek-flash": "low", "glm-flash": "xhigh"}
        self.started_with_model("deepseek-flash")
        self.request(reviewer="pi")
        args = self.reviewer_start()
        self.assertEqual(args[args.index("--thinking") + 1], "xhigh")

    def test_a_pi_reviewer_without_a_level_takes_the_saved_one_of_its_model(self):
        self.store.config.thinking = {"zai/glm-5.3": "xhigh", "start/one": "minimal"}
        self.store.config.start_model = "start/one"
        self.store.config.start_thinking = "low"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="pi", model="zai/glm-5.3")
        args = self.reviewer_start()
        args = args[args.index("--") + 1 :]
        self.assertEqual(args[args.index("--thinking") + 1], "xhigh")

    def test_a_pi_reviewer_without_a_model_takes_the_saved_level_of_start_model(self):
        self.store.config.start_agent = "pi"
        self.store.config.thinking = {"start/one": "xhigh"}
        self.store.config.start_model = "start/one"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="pi")
        args = self.reviewer_start()
        args = args[args.index("--") + 1 :]
        self.assertEqual(args[args.index("--thinking") + 1], "xhigh")

    def test_a_pi_reviewer_takes_the_default_level_without_a_saved_one(self):
        self.store.config.start_agent = "pi"
        self.store.config.thinking = {"other/model": "xhigh"}
        self.store.config.start_model = "start/one"
        self.store.config.start_thinking = "low"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="pi")
        args = self.reviewer_start()
        args = args[args.index("--") + 1 :]
        self.assertEqual(args[args.index("--thinking") + 1], "low")

    def test_a_saved_level_is_never_given_to_claude(self):
        self.store.config.thinking = {"start/one": "xhigh"}
        self.store.config.start_model = "start/one"
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request(reviewer="claude")
        args = self.reviewer_start()
        self.assertNotIn("--thinking", args)

    def test_the_record_logs_and_worker_follow(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        result = self.request(reviewer="pi", model="zai/glm-5.3", then_hunk=True)
        stored = self.records()[self.card.ref]["agent_review"]
        head = self.git(self.worktree, "rev-parse", "HEAD")
        self.assertEqual(
            stored,
            {
                "folder": result["folder"],
                "pane_id": result["pane_id"],
                "kind": "pi",
                "model": "zai/glm-5.3",
                "then_hunk": True,
                "head": head,
            },
        )
        self.assertEqual(self.log(), ["Agent review started: pi (zai/glm-5.3)."])
        self.assertEqual(len(self.workers), 1)
        arguments, log = self.workers[0]
        self.assertEqual(arguments[-4:], ["review-wait", self.card.ref, "--folder", result["folder"]])
        self.assertEqual(log, Path(result["folder"]) / "worker.log")

    def test_a_new_review_removes_the_saved_review(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        records = self.records()
        records[self.card.ref]["agent_reviewed"] = {"head": "abc", "findings": "old.md"}
        (start.state_dir() / "starts.json").write_text(json.dumps(records))
        self.request()
        self.assertNotIn("agent_reviewed", self.records()[self.card.ref])

    def test_a_running_agent_review_blocks_a_second_one(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        self.request()
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref)
        self.assertEqual(raised.exception.code, "review_running")

    def test_a_review_whose_reviewer_is_gone_does_not_block(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        first = self.request()
        self.fake.reviewer_states = [None]
        second = self.request()
        self.assertNotEqual(second["pane_id"], first["pane_id"])

    def test_an_old_record_without_a_base_uses_the_upstream(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")
        records = self.records()
        del records[self.card.ref]["base"]
        (start.state_dir() / "starts.json").write_text(json.dumps(records))
        folder = Path(self.request()["folder"])
        self.assertIn("+a", (folder / "branch.patch").read_text())

    def test_a_worker_that_cannot_start_closes_the_reviewer(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")

        def broken(arguments, log):
            raise OSError("no python")

        with patch.object(agent_review, "start_worker", broken):
            with self.assertRaises(review.ReviewError) as raised:
                self.reviewer.request(self.card.ref)
        self.assertEqual(raised.exception.code, "worker_failed")
        self.assertEqual(len(self.calls("pane", "close")), 1)
        self.assertNotIn("agent_review", self.records()[self.card.ref])

    def test_a_worker_that_cannot_start_records_the_cost_before_the_reviewer_closes(self):
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")

        def broken(arguments, log):
            raise OSError("no python")

        with patch.object(agent_review, "start_worker", broken), mark_captures(self.fake.calls):
            with self.assertRaises(review.ReviewError):
                self.reviewer.request(self.card.ref)
        self.assertTrue(before(self.fake.calls, ["cost", "capture", self.card.ref], ["pane", "close"]))


class WaitTests(AgentReviewTestCase):
    def setUp(self):
        super().setUp()
        self.started()
        self.commit(self.worktree, "a.txt", "a\n", "feat: a")

    def test_findings_go_to_the_log_and_the_card_agent_then_the_pane_closes(self):
        result = self.request()
        self.assertEqual(self.wait(), 0)
        findings = Path(result["folder"]) / "findings.json"
        self.assertEqual(self.calls("pane", "close"), [["pane", "close", result["pane_id"]]])
        self.assertEqual(self.log()[-1], f"Agent review by codex done: 2 problems, 0 questions. {findings}")
        prompt = self.calls("agent", "prompt")[-1]
        self.assertEqual(prompt[2], "w9:p1")
        for part in (
            str(findings),
            "| # | Description | Severity | Agree/Disagree | Reasoning |",
            "one row for each finding",
            "what the problem is",
            "Do not give only the finding's name or number",
            "herdboard log",
            "Do not change any code",
            "Wait for the user",
            "the problems are 1 to P in file order, then the questions continue from P+1",
        ):
            self.assertIn(part, prompt[3])
        notification = self.calls("notification", "show")[-1]
        self.assertEqual(notification[2], f"Agent review of {self.card.ref} done")
        self.assertNotIn("agent_review", self.records()[self.card.ref])
        self.assertEqual(self.calls("plugin", "action", "invoke"), [])

    def test_the_reviewers_cost_stays_on_the_card_after_its_pane_closes(self):
        result = self.request()
        self.fake.cost_agents = [cost_agent("w9:p1", "$1.00"), cost_agent(result["pane_id"], "$0.40", "r1", "codex")]
        self.assertEqual(self.wait(), 0)
        self.assertEqual(self.calls("pane", "close"), [["pane", "close", result["pane_id"]]])
        self.assertEqual(self.fake.cost_agents, [cost_agent("w9:p1", "$1.00")])
        ledger = costs.read(self.config, self.card.ref)
        self.assertEqual([s["pane"] for s in ledger["sessions"]], ["w9:p1", result["pane_id"]])
        self.assertEqual(costs.total(ledger), (1.4, 2))

    def test_the_log_counts_problems_and_questions_but_not_limits(self):
        self.fake.findings = findings_text(
            questions=[{"path": "a.py", "line": None, "concern": "Why?"}], limits=["No display."]
        )
        self.request()
        self.assertEqual(self.wait(), 0)
        self.assertIn("done: 2 problems, 1 questions.", self.log()[-1])

    def reviewer_prompts(self):
        return [c for c in self.calls("agent", "prompt") if c[2] == self.fake.reviewer_pane]

    def test_an_invalid_file_gets_one_repair_prompt_then_the_valid_file_is_delivered(self):
        self.fake.findings = "## Confirmed problems\n- a.py:1: bug.\n"
        self.fake.repaired = findings_text()
        self.fake.reviewer_states = ["working", "idle", "working", "idle"]
        result = self.request()
        self.assertEqual(self.wait(), 0, self.errors.getvalue())
        repairs = self.reviewer_prompts()
        self.assertEqual(len(repairs), 1)
        for part in (str(self.folder / "findings.json"), "is not valid JSON", "Write it again"):
            self.assertIn(part, repairs[0][3])
        self.assertNotIn("\n", repairs[0][3])
        self.assertEqual(self.calls("pane", "close"), [["pane", "close", result["pane_id"]]])
        self.assertIn("done: 2 problems, 0 questions.", self.log()[-1])

    def test_a_repair_prompt_has_no_control_characters_and_a_bounded_size(self):
        self.fake.findings = json.dumps({"version": 1, "problems": [], "questions": [], "limits": [], "a\u0000": 1})
        self.fake.repaired = findings_text()
        self.fake.reviewer_states = ["working", "idle", "working", "idle"]
        self.request()
        self.assertEqual(self.wait(), 0, self.errors.getvalue())
        [repair] = self.reviewer_prompts()
        self.assertFalse(any(not ch.isprintable() for ch in repair[3]), repair[3])
        long = agent_review.OutputWatch("p", self.folder / "findings.json", lambda path: [], "codex reviewer")
        with patch.object(agent_review, "herdr") as herdr:
            long._repair(["x" * 10000] * 10, "idle")
        self.assertLess(len(herdr.call_args.args[3]), agent_review.REPAIR_LIMIT + 1000)

    def test_a_repaired_file_written_during_the_prompt_counts_as_a_change(self):
        path = self.root / "findings.json"
        path.write_text("{ nope")
        watch = agent_review.OutputWatch("p", path, agent_review.findings.problems_of, "codex reviewer")

        def rewrite(*args, **kwargs):
            # The reviewer answers before the prompt call returns.
            path.write_text(findings_text())

        with patch.object(agent_review, "herdr", side_effect=rewrite):
            self.assertIs(watch._repair(["bad"], "idle"), False)
        with patch.object(agent_review, "_reviewer_status", return_value="idle"):
            self.assertIs(watch.poll(), True)

    def test_a_second_invalid_file_fails_the_review(self):
        self.fake.findings = "## Confirmed problems\n- a.py:1: bug.\n"
        self.fake.repaired = json.dumps({"version": 1, "problems": []})
        self.fake.reviewer_states = ["working", "idle", "working", "idle"]
        self.request()
        self.assertEqual(self.wait(), 1)
        self.assertEqual(len(self.reviewer_prompts()), 1)
        self.assertEqual(self.calls("agent", "prompt"), self.reviewer_prompts())
        self.assertIn("Agent review failed: The codex reviewer wrote an invalid", self.log()[-1])
        self.assertIn("questions must be a list", self.log()[-1])
        self.assertNotIn("agent_reviewed", self.records()[self.card.ref])

    def test_a_reviewer_that_worked_and_went_idle_without_the_file_gets_a_repair_prompt(self):
        self.fake.findings = None
        self.fake.repaired = findings_text()
        self.fake.reviewer_states = ["working", "idle", "working", "idle"]
        self.request()
        self.assertEqual(self.wait(), 0, self.errors.getvalue())
        repairs = self.reviewer_prompts()
        self.assertEqual(len(repairs), 1)
        self.assertIn("does not exist", repairs[0][3])

    def test_an_invalid_file_of_a_reviewer_not_detected_yet_is_awaited(self):
        # The reviewer can still be writing the file before Herdr detects it.
        self.fake.reviewer_states = [None, "working", "idle"]
        self.request()
        (self.folder / "findings.json").write_text('{"version": 1, "probl')
        self.assertEqual(self.wait(), 0, self.errors.getvalue())
        self.assertEqual(self.reviewer_prompts(), [])

    def test_a_reviewer_idle_before_it_was_seen_working_gets_no_repair_prompt(self):
        # Herdr can report idle before the reviewer starts its first message: that is no reason to repair.
        self.fake.findings = None
        self.fake.reviewer_states = ["idle", "idle", None]
        self.request()
        self.assertEqual(self.wait(), 1)
        self.assertEqual(self.reviewer_prompts(), [])
        self.assertIn("stopped before it wrote", self.log()[-1])

    def test_the_worker_does_not_accept_a_fifo_review_request(self):
        self.request()
        path = self.folder / "review.json"
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(self.wait(), 1)
        self.assertIn("cannot read the agent review", self.errors.getvalue())
        self.assertEqual(self.calls("pane", "close"), [])

    def test_the_worker_does_not_read_a_symlinked_review_request(self):
        self.request()
        outside = self.root / "outside-review.json"
        outside.write_text((self.folder / "review.json").read_text())
        path = self.folder / "review.json"
        path.unlink()
        path.symlink_to(outside)
        self.assertEqual(self.wait(), 1)
        self.assertIn("not a regular file", self.errors.getvalue())
        self.assertEqual(self.calls("pane", "close"), [])

    def test_ready_findings_save_the_reviewed_head(self):
        result = self.request()
        self.assertEqual(self.wait(), 0)
        self.assertEqual(
            self.records()[self.card.ref]["agent_reviewed"],
            {
                "head": self.git(self.worktree, "rev-parse", "HEAD"),
                "findings": str(Path(result["folder"]) / "findings.json"),
            },
        )

    def test_a_failed_review_saves_no_reviewed_head(self):
        self.fake.findings = None
        self.fake.reviewer_states = ["working", None]
        self.request()
        self.assertEqual(self.wait(), 1)
        self.assertNotIn("agent_reviewed", self.records()[self.card.ref])

    def test_a_failed_review_followed_by_a_file_only_retry_delivers_the_second_findings(self):
        self.fake.findings = None
        self.fake.reviewer_states = ["working", None]
        self.request()
        self.assertEqual(self.wait(), 1)
        self.fake.reviewer_states = ["idle"]
        result = self.request(reviewer="pi")
        findings = Path(result["folder"]) / "findings.json"
        findings.write_text(NO_FINDINGS)
        self.assertEqual(self.wait(), 0)
        self.assertEqual(self.errors.getvalue(), "")
        self.assertIn(str(findings), self.calls("agent", "prompt")[-1][3])

    def test_a_late_failed_worker_does_not_clear_the_retry_record(self):
        first = self.request()
        self.fake.reviewer_states = [None]
        second = self.request()
        self.fake.reviewer_states = ["working", None]
        self.fake.findings = None
        log_before = self.log()
        notifications_before = len(self.calls("notification", "show"))
        with (
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(
                agent_review, "_wait_for_findings", side_effect=review.ReviewError("Reviewer stopped", "review_failed")
            ),
        ):
            self.assertEqual(agent_review.wait(self.store, self.card.ref, Path(first["folder"])), 0)
        self.assertEqual(self.log(), log_before)
        self.assertEqual(len(self.calls("notification", "show")), notifications_before)
        self.assertEqual(self.records()[self.card.ref]["agent_review"]["folder"], second["folder"])
        self.fake.reviewer_states = ["idle"]
        (self.folder / "findings.json").write_text(NO_FINDINGS)
        self.assertEqual(self.wait(), 0)
        self.assertIn(str(self.folder / "findings.json"), self.calls("agent", "prompt")[-1][3])

    def test_a_late_successful_worker_does_not_deliver_the_replaced_review(self):
        first = self.request(then_hunk=True)
        self.fake.reviewer_states = [None]
        second = self.request()
        first_folder = Path(first["folder"])
        (first_folder / "findings.json").write_text(self.fake.findings)
        log_before = self.log()
        prompts_before = len(self.calls("agent", "prompt"))
        notifications_before = len(self.calls("notification", "show"))
        self.fake.reviewer_states = ["idle"]
        self.fake.reviewer_pane = first["pane_id"]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(agent_review.wait(self.store, self.card.ref, first_folder), 0)
        self.assertEqual(self.log(), log_before)
        self.assertEqual(len(self.calls("agent", "prompt")), prompts_before)
        self.assertEqual(len(self.calls("notification", "show")), notifications_before)
        self.assertEqual(self.calls("plugin", "action", "invoke"), [])
        self.assertIn(["pane", "close", first["pane_id"]], self.calls("pane", "close"))
        record = self.records()[self.card.ref]
        self.assertEqual(record["agent_review"]["folder"], second["folder"])
        self.assertNotIn("agent_reviewed", record)

    def test_a_late_worker_after_the_retry_finished_does_not_deliver(self):
        first = self.request()
        self.fake.reviewer_states = [None]
        self.request()
        first_folder = Path(first["folder"])
        (first_folder / "findings.json").write_text(self.fake.findings)
        self.fake.reviewer_states = ["idle"]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.wait(), 0)
        record_before = self.records()[self.card.ref]
        log_before = self.log()
        prompts_before = len(self.calls("agent", "prompt"))
        notifications_before = len(self.calls("notification", "show"))
        self.fake.reviewer_states = ["idle"]
        self.fake.reviewer_pane = first["pane_id"]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(agent_review.wait(self.store, self.card.ref, first_folder), 0)
        self.assertEqual(self.log(), log_before)
        self.assertEqual(len(self.calls("agent", "prompt")), prompts_before)
        self.assertEqual(len(self.calls("notification", "show")), notifications_before)
        self.assertEqual(self.records()[self.card.ref], record_before)
        self.assertNotIn("agent_review", self.records()[self.card.ref])

    def test_delivery_failure_is_not_reported_as_success(self):
        self.request()
        real_command = self.fake

        def failed_wait(argv, timeout=120):
            if argv[1:3] == ["agent", "wait"]:
                return self.fake.reply(argv, error="timeout")
            return real_command(argv, timeout)

        with patch.object(start, "command", side_effect=failed_wait):
            self.assertEqual(self.wait(), 1)
        self.assertEqual(self.calls("agent", "prompt"), [])
        self.assertIn("cannot prompt", self.errors.getvalue())
        self.assertTrue(any("done: 2 problems, 0 questions" in entry for entry in self.log()))
        self.assertIn(str(self.folder / "findings.json"), self.log()[-1])
        self.assertEqual(self.calls("notification", "show")[-1][2], f"Agent review of {self.card.ref} delivery failed")

    def test_a_prompt_failure_reports_completed_findings_and_delivery_failure(self):
        self.request()
        real_command = self.fake

        def failed_prompt(argv, timeout=120):
            if argv[1:3] == ["agent", "prompt"]:
                return self.fake.reply(argv, error="agent_blocked")
            return real_command(argv, timeout)

        with patch.object(start, "command", side_effect=failed_prompt):
            self.assertEqual(self.wait(), 1)
        self.assertIn("cannot prompt", self.errors.getvalue())
        self.assertTrue(any("done: 2 problems, 0 questions" in entry for entry in self.log()))
        self.assertTrue(self.log()[-1].startswith("Agent review delivery failed:"))
        self.assertIn(str(self.folder / "findings.json"), self.log()[-1])
        self.assertEqual(self.calls("notification", "show")[-1][2], f"Agent review of {self.card.ref} delivery failed")

    def test_the_answer_command_uses_the_worker_config_file(self):
        self.request()
        custom = self.root / "custom.toml"
        with contextlib.redirect_stderr(io.StringIO()):
            agent_review.wait(self.store, self.card.ref, self.folder, config_file=custom)
        self.assertIn(f"--config {custom} log {self.card.ref}", self.calls("agent", "prompt")[-1][3])

    def test_the_prompt_waits_for_a_busy_card_agent(self):
        self.request()
        self.wait()
        waits = [i for i, c in enumerate(self.fake.calls) if c[:2] == ["agent", "wait"]]
        prompts = [i for i, c in enumerate(self.fake.calls) if c[:2] == ["agent", "prompt"]]
        self.assertEqual(self.fake.calls[waits[0]][2:5], ["w9:p1", "--until", "idle"])
        self.assertLess(waits[0], prompts[0])

    def test_both_opens_hunk_after_the_findings(self):
        self.request(then_hunk=True)
        self.wait()
        self.assertEqual(len(self.calls("plugin", "action", "invoke")), 1)
        self.assertEqual(self.records()[self.card.ref]["review_pane"], "w9:p3:hunk")

    def test_a_reviewer_that_stops_without_findings_fails_without_a_prompt(self):
        self.fake.findings = None
        self.fake.reviewer_states = ["working", None]
        self.request(then_hunk=True)
        self.assertEqual(self.wait(), 1)
        self.assertIn("stopped before it wrote", self.errors.getvalue())
        self.assertTrue(
            any(
                entry.startswith("Agent review failed: The codex reviewer stopped before it wrote")
                for entry in self.log()
            )
        )
        self.assertEqual(self.calls("agent", "prompt"), [])
        self.assertEqual(self.calls("notification", "show")[-1][2], f"Agent review of {self.card.ref} failed")
        self.assertEqual(len(self.calls("plugin", "action", "invoke")), 1)
        self.assertNotIn("agent_review", self.records()[self.card.ref])

    def test_a_reviewer_not_detected_yet_is_still_awaited(self):
        self.fake.reviewer_states = [None, "working", "idle"]
        self.request()
        self.assertEqual(self.wait(), 0)

    def test_a_review_that_takes_too_long_fails(self):
        self.fake.reviewer_states = ["working"] * 3
        self.fake.findings = None
        self.request()
        with patch.object(agent_review, "REVIEW_TIMEOUT_SECONDS", 0):
            self.assertEqual(self.wait(), 1)
        self.assertIn("did not finish", self.log()[-1])
        self.assertIn("did not finish", self.errors.getvalue())

    def test_a_finished_card_only_loses_the_reviewer_pane(self):
        result = self.request()
        records = self.records()
        records.pop(self.card.ref)
        (start.state_dir() / "starts.json").write_text(json.dumps(records))
        self.assertEqual(self.wait(), 0)
        self.assertEqual(self.calls("pane", "close"), [["pane", "close", result["pane_id"]]])
        self.assertEqual(self.calls("agent", "prompt"), [])
        self.assertEqual(self.errors.getvalue(), "")


class AgentReviewCliTests(CliTestCase):
    def test_human_and_agent_are_exclusive(self):
        data = self.run_json("review", "t123", "--human", "--agent", directory=self.plain, expect=1)
        self.assertEqual(data["error"]["code"], "usage")

    def test_review_options_need_an_agent_review(self):
        data = self.run_json("review", "t123", "--model", "opus", directory=self.plain, expect=1)
        self.assertEqual(data["error"]["code"], "usage")

    def test_both_on_the_command_line_is_refused(self):
        card = self.run_json("add", "Research corvid memory", directory=self.plain)["card"]
        folder = self.todos / ".herdboard" / "work" / card["ref"]
        folder.mkdir(parents=True)
        start._write(
            start.state_dir() / "starts.json",
            {
                card["ref"]: {
                    "ref": card["ref"],
                    "mode": "repoless",
                    "workspace_id": "x1",
                    "pane_id": "x1:p1",
                    "worktree_path": str(folder),
                }
            },
        )
        data = self.run_json("review", card["ref"], "--both", directory=self.plain, expect=1)
        self.assertEqual(data["error"]["code"], "no_repository")

    def test_agent_and_both_pass_the_reviewer_choice(self):
        calls = []

        def fake_request(reviewer_self, ref, reviewer=None, model=None, thinking=None, then_hunk=False):
            calls.append((ref, reviewer, model, thinking, then_hunk, reviewer_self.config_file))
            return {
                "ref": ref,
                "reviewer": reviewer or "claude",
                "model": model,
                "pane_id": "w9:p2",
                "folder": "/f",
                "then_hunk": then_hunk,
            }

        with patch.object(agent_review.AgentReviewer, "request", fake_request):
            data = self.run_json(
                "review",
                "t123",
                "--agent",
                "--reviewer",
                "pi",
                "--model",
                "zai/glm-5.3",
                "--thinking",
                "high",
                directory=self.plain,
            )
            self.assertEqual(data["pane_id"], "w9:p2")
            out, _ = self.run_cli("review", "t123", "--both", "--model", "opus", directory=self.plain)
        self.assertEqual(
            [c[:5] for c in calls], [("t123", "pi", "zai/glm-5.3", "high", False), ("t123", None, "opus", None, True)]
        )
        self.assertIsNotNone(calls[0][5])
        self.assertIn("t123: agent review by claude (opus) in pane w9:p2", out)
        self.assertIn("Hunk opens when the findings are ready", out)


LINEAR_ISSUE = {
    "id": "i7",
    "identifier": "ENG-7",
    "title": "Map corvid caches",
    "description": "Find where the caches are.\n\nReport the sites.",
    "state": {"name": "In Progress", "type": "started"},
    "labels": [],
    "project": None,
    "team": {"key": "ENG", "id": "team-eng"},
    "url": "https://linear.app/acme/issue/ENG-7",
    "branchName": "nate/eng-7",
    "sortOrder": 1.0,
    "attachments": [],
}


class FakeIssueWriter:
    """A Linear writer that serves one issue without a network."""

    def __init__(self, issue):
        self._issue = issue

    def online(self):
        return contextlib.nullcontext(self)

    def issue(self, ref):
        return self._issue


class LinearRequestTests(AgentReviewTestCase):
    def test_a_repoless_linear_review_reads_the_issue(self):
        folder = start.work_folder(self.config, "ENG-7")
        folder.mkdir(parents=True)
        start._write(
            start.state_dir() / "starts.json",
            {
                "i7": {
                    "ref": "ENG-7",
                    "mode": "repoless",
                    "workspace_id": "x9",
                    "pane_id": "x9:p1",
                    "worktree_path": str(folder),
                    "agent": "claude",
                    "agent_name": "hb-eng-7",
                }
            },
        )
        self.fake.agent = True
        source = self.root / "findings.json"
        source.write_text("# Findings\n\nCaches are here.\n", encoding="utf-8")
        attachments.add(self.store, "ENG-7", source)
        reviewer = agent_review.AgentReviewer(self.store, self.repo, writer=FakeIssueWriter(LINEAR_ISSUE))
        result = reviewer.request("ENG-7")
        request = (Path(result["folder"]) / "request.md").read_text(encoding="utf-8")
        self.assertIn("Map corvid caches", request)
        self.assertIn("Find where the caches are.", request)
        self.assertIn("Report the sites.", request)
        self.assertIn("no repository", request)


class NoRepositoryAgentReviewTests(AgentReviewTestCase):
    """An agent review of a repoless card reads its attachments instead of a diff."""

    def setUp(self):
        super().setUp()
        self.card = self.store.add(self.store.ensure_inbox(), "Research corvid memory")
        self.result = self.starter.start(self.card.ref, no_repo=True, agent="pi", no_agent=True)
        self.card_folder = start.work_folder(self.config, self.card.ref)
        self.final = ""

    def attach(self, name: str, text: str) -> None:
        source = self.root / name
        source.write_text(text, encoding="utf-8")
        attachments.add(self.store, self.card.ref, source)

    def request(self, **options):
        result = self.reviewer.request(self.card.ref, **options)
        self.fake.review_folder = self.folder = Path(result["folder"])
        return result

    def test_a_repoless_card_without_attachments_has_nothing_to_review(self):
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref)
        self.assertEqual(raised.exception.code, "nothing_to_review")
        self.assertFalse(self.calls("pane", "split"))

    def test_a_plan_alone_is_not_a_reviewed_result(self):
        self.attach("plan.md", "# Plan\n\nDo the research.\n")
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref)
        self.assertEqual(raised.exception.code, "nothing_to_review")

    def test_both_is_refused_before_the_reviewer_starts(self):
        with self.assertRaises(review.ReviewError) as raised:
            self.reviewer.request(self.card.ref, then_hunk=True)
        self.assertEqual(raised.exception.code, "no_repository")
        self.assertFalse(self.calls("pane", "split"))

    def test_the_review_lists_the_attachments_and_runs_in_the_card_folder(self):
        self.attach("plan.md", "# Plan\n\nDo the research.\n")
        self.attach("findings.md", "# Findings\n\nCorvids cache food.\n")
        result = self.request()
        self.assertEqual(result["reviewer"], "pi")
        split = self.calls("pane", "split")[0]
        self.assertEqual(split[split.index("--cwd") + 1], str(self.card_folder))
        request = (self.folder / "request.md").read_text(encoding="utf-8")
        attachment = attachments.folder(self.config, self.card.ref) / "findings.md"
        self.assertIn(f"- `{attachment}`", request)
        self.assertIn(f"Working folder: `{self.card_folder}`", request)
        self.assertIn("no repository", request)
        self.assertIn("plan.md", request)
        self.assertIn("When the change has a page", request)
        self.assertIn("terminal-browser open --no-merge --split right", request)
        self.assertIn("terminal-browser action --browser <key> -- close", request)
        self.assertIn("Do not run `terminal-browser shutdown`", request)
        self.assertIn("stays listed", request)
        self.assertIn("Do not start a server.", request)
        self.assertFalse((self.folder / "branch.patch").exists())
        self.assertFalse((self.folder / "uncommitted.patch").exists())

    def test_the_findings_reach_the_card_agent(self):
        self.attach("findings.md", "# Findings\n\nCorvids cache food.\n")
        self.request()
        code = self.wait()
        self.assertEqual(code, 0, self.errors.getvalue())
        prompt = next(c for c in self.calls("agent", "prompt") if c[2] == self.result["pane_id"])
        self.assertIn("findings.json", prompt[-1])
