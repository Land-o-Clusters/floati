"""R12 Am5.14: when a journal's kept rows prove that no pair row is missing.

Each case is a whole history with one thing wrong. The real ceremonies are tests/test_cross_pair_services.py's.
"""
from unittest import TestCase

from floati.cross_coordinates import refold_trust, trust_coordinate, trust_genesis, trust_step_head


END = "disable_complete"


def history(*enables, first=1):
    """Trust rows as the journal writes them, each with its count and digest. An enable is a list of phases and pair rows."""
    rows = []
    for number, steps in enumerate(enables, first):
        enable = f"{number:032x}"
        coordinate = None
        for step in ("enable_started", "enable_complete", *steps):
            kind = "cross_optin" if step.startswith(("enable", "disable")) else step.split()[0]
            row = {"kind": kind, "enable_id": enable, "enable_generation": number, "id": f"{number}-{step}"}
            row.update({"phase": step} if kind == "cross_optin" else {"pair_id": step.split()[1] * 32, "label": step})
            _, _, count, head = coordinate or trust_genesis(row)
            count, new = count + 1, trust_step_head(row, head, count + 1)
            rows.append(dict(row, prev_trust_digest=head, trust_count=count, trust_head=new, seq=len(rows) + 1, prev="x"))
            coordinate = enable, number, count, new
        rows.append({"kind": "remote_inbound", "id": f"traffic-{number}"})
    return rows


A, B, GONE = "cross_pair_active a", "cross_pair_active b", "cross_pair_revoked a"
OFF = ["disable_started", END]


class PairHistoryTests(TestCase):
    def test_a_whole_history_folds_to_its_own_end_over_any_number_of_enables(self):
        for enables in ([[]], [[A]], [[A, GONE, B]], [[A, GONE, *OFF], [B]], [[A, *OFF], OFF, []]):
            with self.subTest(enables=enables):
                rows = history(*enables)
                self.assertEqual(trust_coordinate(rows), refold_trust(rows))
                self.assertEqual((len(enables), len(enables[-1]) + 2), refold_trust(rows)[1:3])

    def test_a_carried_checkpoint_does_not_hide_what_came_before_it(self):
        rows = history([A, GONE, B])
        enable, epoch, count, head = trust_coordinate(rows)
        carried = {"kind": "cross_trust_checkpoint", "schema_version": 1, "id": "c", "enable_id": enable,
                   "enable_generation": epoch, "trust_count": count, "trust_head": head}
        self.assertEqual((enable, epoch, count, head), refold_trust([*rows, carried]))
        for lost in range(len(rows)):
            if rows[lost]["kind"] == "remote_inbound":
                continue
            with self.subTest(lost=rows[lost]["id"]):
                kept = [*rows[:lost], *rows[lost + 1:], carried]
                self.assertEqual((enable, epoch, count, head), trust_coordinate(kept), "the checkpoint alone shows no loss")
                self.assertNotEqual((enable, epoch, count, head), refold_trust(kept))

    def test_every_change_to_a_history_ends_the_proof(self):
        rows = history([A, GONE, *OFF], [B, "cross_pair_active c"], )
        whole = refold_trust(rows)
        self.assertIsNotNone(whole)
        index = {row["id"]: number for number, row in enumerate(rows)}

        def changed(identity, **fields):
            number = index[identity]
            return [*rows[:number], dict(rows[number], **fields), *rows[number + 1:]]

        def without(*identities):
            return [row for row in rows if row["id"] not in identities]

        def swapped(one, other):
            moved = list(rows)
            moved[index[one]], moved[index[other]] = moved[index[other]], moved[index[one]]
            return moved

        cases = {
            "a pair row is gone": without(f"1-{A}"), "a revocation is gone": without(f"1-{GONE}"),
            "a row of the last enable is gone": without(f"2-{B}"), "another pair ID": changed(f"1-{A}", pair_id="e" * 32),
            "another count": changed(f"1-{A}", trust_count=9), "another digest": changed(f"1-{A}", trust_head="0" * 64),
            "another predecessor": changed(f"1-{A}", prev_trust_digest="0" * 64),
            "two rows swapped": swapped(f"1-{A}", f"1-{GONE}"),
            "the first enable is gone": [row for row in rows if row.get("enable_generation") != 1],
            "an enable has no end": without(f"1-{END}"),
            "a start is gone": without("2-enable_started"),
            "an old row without a chain": [{key: value for key, value in row.items() if key not in (
                "prev_trust_digest", "trust_count", "trust_head")} for row in rows],
        }
        for name, history_ in cases.items():
            with self.subTest(name):
                self.assertIsNone(refold_trust(history_))
        # The end of the last enable shows only against the anchor: without it the fold is whole, and shorter.
        self.assertNotEqual(whole, refold_trust(without("2-cross_pair_active c")))
        self.assertIsNone(refold_trust(history([A], first=2)), "a first enable that is not number 1")
        middle = history([A, *OFF], OFF, [B])
        self.assertIsNotNone(refold_trust(middle))
        self.assertIsNone(refold_trust([row for row in middle if row.get("enable_generation") != 2]))
        self.assertIsNone(refold_trust([]))
