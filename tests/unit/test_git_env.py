import subprocess
import tempfile
import unittest


class GitEnvironmentTests(unittest.TestCase):
    def test_tests_do_not_read_the_git_config_of_the_machine(self):
        with tempfile.TemporaryDirectory() as folder:
            found = subprocess.run(
                ["git", "config", "--list", "--name-only"], cwd=folder, capture_output=True, text=True, check=True
            )
        self.assertEqual(found.stdout.split(), [])

    def test_a_commit_needs_no_identity_of_its_own(self):
        with tempfile.TemporaryDirectory() as folder:
            for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
                subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)
            found = subprocess.run(
                ["git", "log", "-1", "--format=%an <%ae> %cn <%ce>"],
                cwd=folder,
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(found.stdout.strip(), "Test <test@example.com> Test <test@example.com>")
