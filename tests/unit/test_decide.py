import json
import os
from pathlib import Path
from unittest import mock

from herdboard import decision, start
from support.herdboard_cli import CliTestCase
from support.herdboard_start import FakeHerdr


class ParseNumbersTests(CliTestCase):
    def test_comma_list_gives_sorted_numbers_once_each(self):
        self.assertEqual(decision.parse_numbers("3, 1,3"), [1, 3])

    def test_rejects_words_zero_and_empty_items(self):
        for text in ("1,x", "0", "1,,2", "-1", ""):
            with self.subTest(text=text), self.assertRaises(decision.DecisionError) as raised:
                decision.parse_numbers(text)
            self.assertEqual(raised.exception.code, "usage")


class DecideTests(CliTestCase):
    """`decide` logs a review decision, moves the card to In progress and prompts the card's agent with it."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("HERDR_PANE_ID", None)
        self.ref = self.run_json("add", "ship", "--column", "Review")["card"]["ref"]
        self.start_record()
        self.fake = FakeHerdr(Path(self.tmp.name))
        self.fake.agent = True
        self.enterContext(mock.patch.object(start, "command", self.fake))

    def start_record(self, **fields):
        values = {"ref": self.ref, "agent_name": f"hb-{self.ref}", "pane_id": "w9:p1", **fields}
        record = {key: value for key, value in values.items() if value is not None}
        state = Path(os.environ["XDG_STATE_HOME"]) / "herdboard"
        state.mkdir(parents=True, exist_ok=True)
        (state / "starts.json").write_text(json.dumps({self.ref: record}))

    def prompts(self):
        return [call[3] for call in self.fake.calls if call[:2] == ["agent", "prompt"]]

    def log(self):
        return self.run_json("show", self.ref)["log"]

    def test_decision_is_logged_moved_and_sent(self):
        data = self.run_json("decide", self.ref, "--fix", "1,3", "--skip", "2,4", "--note", "keep the API")
        self.assertEqual(data["decision"], {"fix": [1, 3], "skip": [2, 4], "note": "keep the API"})
        self.assertEqual((data["agent"], data["pane_id"]), (f"hb-{self.ref}", "w9:p1"))
        self.assertEqual(data["card"]["column"], "In progress")
        self.assertEqual(self.log()[-1]["message"], "Review decision: fix 1, 3. Skip 2, 4. Note: keep the API")
        [prompt] = self.prompts()
        self.assertTrue(
            prompt.startswith(
                f"The user decided on the agent review of card {self.ref}: fix 1, 3. Skip 2, 4. Note: keep the API"
            ),
            prompt,
        )
        command = start.herdboard_command(self.config)
        self.assertIn(f"`{command} --json move {self.ref} Review`", prompt)

    def test_prompt_names_the_last_findings_file(self):
        self.start_record(agent_reviewed={"head": "abc", "findings": "/tmp/r/findings.md"})
        self.run_json("decide", self.ref, "--fix", "2")
        self.assertIn("The findings: /tmp/r/findings.md.", self.prompts()[0])

    def test_skip_only_keeps_the_column_and_says_to_change_nothing(self):
        data = self.run_json("decide", self.ref, "--skip", "1,2")
        self.assertIsNone(data["card"])
        self.assertEqual(self.run_json("show", self.ref)["card"]["column"], "Review")
        prompt = self.prompts()[0]
        self.assertIn("Skip 1, 2.", prompt)
        self.assertIn("Change no code for this review.", prompt)
        self.assertNotIn("move", prompt)

    def test_note_alone_is_a_decision(self):
        data = self.run_json("decide", self.ref, "--note", "fix only the typo")
        self.assertEqual(data["decision"], {"fix": [], "skip": [], "note": "fix only the typo"})
        self.assertEqual(self.log()[-1]["message"], "Review decision: Note: fix only the typo")

    def test_text_output(self):
        out, _ = self.run_cli("decide", self.ref, "--fix", "1")
        self.assertEqual(
            out, f"{self.ref}: sent the review decision to agent hb-{self.ref}; the card is in In progress\n"
        )

    def test_skip_only_text_output(self):
        out, _ = self.run_cli("decide", self.ref, "--skip", "1")
        self.assertEqual(out, f"{self.ref}: sent the review decision to agent hb-{self.ref}\n")

    def test_no_decision_is_a_usage_error(self):
        data = self.run_json("decide", self.ref, expect=1)
        self.assertEqual(data["error"]["code"], "usage")
        self.assertEqual(self.prompts(), [])

    def test_a_number_in_fix_and_skip_is_a_usage_error(self):
        data = self.run_json("decide", self.ref, "--fix", "1,2", "--skip", "2", expect=1)
        self.assertEqual(data["error"]["code"], "usage")
        self.assertIn("2", data["error"]["message"])

    def test_bad_number_is_a_usage_error(self):
        data = self.run_json("decide", self.ref, "--fix", "one", expect=1)
        self.assertEqual(data["error"]["code"], "usage")

    def test_card_without_a_start_record_is_not_started(self):
        (Path(os.environ["XDG_STATE_HOME"]) / "herdboard" / "starts.json").write_text("{}")
        data = self.run_json("decide", self.ref, "--fix", "1", expect=1)
        self.assertEqual(data["error"]["code"], "not_started")
        self.assertEqual(self.run_json("show", self.ref)["card"]["column"], "Review")
        self.assertEqual(self.log(), [])

    def test_no_live_agent_changes_nothing(self):
        self.fake.agent = False
        data = self.run_json("decide", self.ref, "--fix", "1", expect=1)
        self.assertEqual(data["error"]["code"], "agent_unavailable")
        self.assertEqual(self.run_json("show", self.ref)["card"]["column"], "Review")
        self.assertEqual(self.log(), [])
        self.assertEqual(self.prompts(), [])

    def test_failed_prompt_keeps_the_decision_and_logs_the_failure(self):
        self.fake.fail = "agent prompt"
        data = self.run_json("decide", self.ref, "--fix", "1", expect=1)
        self.assertIn("test failure", data["error"]["message"])
        messages = [entry["message"] for entry in self.log()]
        self.assertEqual(messages[0], "Review decision: fix 1.")
        self.assertTrue(messages[1].startswith("The review decision did not reach the agent: "), messages)

    def test_card_already_in_progress_stays(self):
        self.run_json("move", self.ref, "In progress")
        data = self.run_json("decide", self.ref, "--fix", "1")
        self.assertEqual(data["card"]["column"], "In progress")
