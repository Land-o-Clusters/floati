"""The private word file: what a tree without it does, and what a broken one does."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from floati.identity_fence import OWNER_WORDS_RELATIVE, owner_words


WORDS = {"account": "samplepersonname", "address": "sample@example.invalid",
         "first_name": "sample", "surname": "personname"}


class OwnerWordsFileTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.file = self.root / OWNER_WORDS_RELATIVE
        self.file.parent.mkdir()

    def test_a_tree_without_the_file_knows_no_words(self) -> None:
        self.assertEqual({}, owner_words(self.root))

    def test_a_whole_file_is_read(self) -> None:
        self.file.write_text(json.dumps({"schema_version": 0, **WORDS}), encoding="utf-8")
        self.assertEqual(WORDS, owner_words(self.root))

    def test_a_broken_file_is_an_error_and_not_an_empty_list(self) -> None:
        for body in ("", "[]", json.dumps(WORDS), json.dumps({"schema_version": 0, **WORDS, "surname": ""}),
                     json.dumps({"schema_version": 0, "account": "samplepersonname"})):
            with self.subTest(body=body[:40]):
                self.file.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError):
                    owner_words(self.root)


if __name__ == "__main__":
    unittest.main()
