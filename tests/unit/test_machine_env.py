import os
import unittest
from pathlib import Path

from herdboard import start
from herdboard.config import Config, config_path


class MachineEnvironmentTests(unittest.TestCase):
    def test_no_home_folder_exists(self):
        self.assertFalse(Path.home().exists())

    def test_the_default_config_file_and_state_folder_are_in_the_missing_home_folder(self):
        for path in (config_path(), start.state_dir()):
            with self.subTest(path=path):
                self.assertTrue(path.is_relative_to(Path.home()))

    def test_pi_and_codex_have_no_settings(self):
        self.assertEqual(start.pi_settings(), {})
        self.assertEqual(start.codex_model_choices(Config()), (None, []))

    def test_the_herdr_binary_does_not_exist(self):
        with self.assertRaises(start.StartError) as raised:
            start.herdr("workspace", "list")
        self.assertEqual(raised.exception.code, "herdr_unavailable")

    def test_no_test_runs_in_a_herdr_pane(self):
        self.assertEqual([name for name in os.environ if name.startswith("HERDR_")], ["HERDR_BIN_PATH"])

    def test_no_linear_key_is_set(self):
        self.assertFalse(Config().linear.key_configured)


if __name__ == "__main__":
    unittest.main()
