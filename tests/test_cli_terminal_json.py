"""Terminal controls are escaped without changing the JSON value."""
import io
import json
import unittest
from contextlib import redirect_stdout

from floati.cli import _emit


class TerminalJsonTests(unittest.TestCase):
    def test_controls_are_codes_and_words_stay_readable(self):
        controls = "".join(map(chr, range(127, 160))) + "\u061c\u200e\u200f\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        value = "café 🪷" + controls + r"\u009b"
        out = io.StringIO()
        with redirect_stdout(out):
            _emit("inbox", "ok", {"note": value}, 0)
        text = out.getvalue()
        self.assertEqual(value, json.loads(text)["evidence"]["note"])
        self.assertIn("café 🪷", text)
        for char in controls:
            self.assertNotIn(char, text)
            self.assertIn("\\u%04x" % ord(char), text)
