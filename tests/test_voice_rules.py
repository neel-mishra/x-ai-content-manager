"""Regression tests for hard voice rules. Run: python3 -m unittest discover -s tests"""
import unittest

from app.style_checks import check_style


class TestNeelVoice(unittest.TestCase):
    def test_em_dash_is_blocked(self):
        result = check_style("AI evaluation requires context — not just labels.", "post")
        self.assertFalse(result["passes_mechanical_checks"])
        self.assertTrue(any("Em dash" in x for x in result["blocking"]))

    def test_colon_is_allowed(self):
        result = check_style(
            "Before retraining a model, triage three layers: model behavior, labels, and requirements.",
            "post",
        )
        self.assertFalse(any("Em dash" in x for x in result["blocking"]))
        self.assertTrue(result["passes_mechanical_checks"])

    def test_long_post_is_blocked(self):
        result = check_style("a" * 281, "post")
        self.assertFalse(result["passes_mechanical_checks"])


if __name__ == "__main__":
    unittest.main()
