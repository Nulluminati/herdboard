import unittest

from support.herdboard_prompts import CASES, expected


class DefaultPromptTests(unittest.TestCase):
    """With no override files, every prompt is the text that herdboard always wrote."""

    def test_default_prompts_match_the_fixtures(self):
        for case, build in CASES.items():
            with self.subTest(case=case):
                self.assertEqual(build(None), expected(case))


if __name__ == "__main__":
    unittest.main()
