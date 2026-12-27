"""Every floati command in docs/CROSS-MACHINE.md must parse as a person would type it."""
from pathlib import Path
import re
import shlex
import unittest

from floati.cli import _parser
from floati.errors import ProtocolRefusal


GUIDE = Path(__file__).resolve().parents[1] / "docs" / "CROSS-MACHINE.md"
_BLOCK = re.compile(r"^```sh\n(.*?)^```$", re.MULTILINE | re.DOTALL)
_SEPARATORS = frozenset({"|", ";", "&", "&&", "||"})


def documented_commands(text):
    """The arguments of each `floati` call in the shell blocks, with variables left as written."""
    commands = []
    for block in _BLOCK.findall(text):
        for line in block.replace("\\\n", " ").splitlines():
            words = shlex.shlex(line, posix=True, punctuation_chars="|;&")
            words.whitespace_split = True
            part = []
            for word in [*words, ";"]:
                if word not in _SEPARATORS:
                    part.append(word)
                    continue
                if part[:1] == ["floati"]:
                    commands.append(part[1:])
                part = []
    return commands


class CrossMachineGuideTests(unittest.TestCase):
    def test_the_warning_precedes_both_ways_to_end_a_pair(self):
        text = " ".join(GUIDE.read_text(encoding="utf-8").split())
        for verb in ("unpair", "disable"):
            self.assertIn("unfinished messages leave the inbox", text.split(f"floati cross {verb} --root", 1)[0])

    def test_each_documented_command_parses(self):
        commands = documented_commands(GUIDE.read_text(encoding="utf-8"))
        for arguments in commands:
            with self.subTest(command=" ".join(arguments)):
                _parser().parse_args(arguments)
        # An empty list would pass the loop above. These are the steps the page exists for.
        steps = {" ".join(arguments[:3 if arguments[1] == "pair" else 2]) for arguments in commands
                 if arguments[0] == "cross"}
        self.assertLessEqual({"cross python", "cross enable", "cross pair show", "cross pair join",
                              "cross status", "cross unpair", "cross disable"}, steps)
        self.assertLessEqual({"ask", "send", "inbox", "ack", "uninstall"}, {arguments[0] for arguments in commands})

    def test_a_wrong_option_and_a_command_behind_a_pipe_are_seen(self):
        text = '```sh\nprintf x | floati ack --root "$ROOT" \\\n  --token x\n```\n'
        self.assertEqual([["ack", "--root", "$ROOT", "--token", "x"]], documented_commands(text))
        with self.assertRaises(ProtocolRefusal):
            _parser().parse_args(documented_commands(text)[0])


if __name__ == "__main__":
    unittest.main()
