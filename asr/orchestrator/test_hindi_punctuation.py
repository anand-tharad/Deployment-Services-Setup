"""CPU-only punctuation reconstruction tests.

From the deployment root:

    python3 tests/test_punctuation.py --unit
    python3 -m unittest discover -s asr/orchestrator -p test_hindi_punctuation.py
"""

import re
import unittest

from hindi_punctuation import restore_punctuation


class RestorePunctuationTest(unittest.TestCase):
    def test_preserves_decimal_range_and_existing_punctuation(self):
        text = "1.5 साल, 4 to 5 दिन"
        words = list(re.finditer(r"\S+", text))
        result = restore_punctuation(
            text, [word.span() for word in words], [0] * len(words), [0, 2, 2, 2, 0, 4]
        )
        self.assertEqual(result, "1.5 साल, 4 to 5 दिन।")

    def test_preserves_source_after_last_model_offset(self):
        text = "पहले शब्द और बाकी वाक्य"
        first = re.search(r"\S+", text)
        self.assertEqual(
            restore_punctuation(text, [(0, 0), first.span()], [1, 0], [4, 2]),
            "पहले, शब्द और बाकी वाक्य",
        )


if __name__ == "__main__":
    unittest.main()
