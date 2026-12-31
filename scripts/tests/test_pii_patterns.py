"""The pattern PII scrubber of the guardrail audit log (#1115).

Standard library only. Runs on the host, or in the built API image with no
network (`19_audit.sh`):

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_pii_patterns.py
"""
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api"))

from services import pii_patterns
from services.pii_patterns import Match, find, scrub


class KindTests(unittest.TestCase):
    def check(self, cases):
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(scrub(text), expected)

    def test_email(self):
        self.check([("mail jo.doe+x@example.co.uk now", "mail [EMAIL] now"),
                    ("A_B%c-d@sub.example.org.", "[EMAIL]."),
                    ("not@an-address", "not@an-address")])

    def test_phone(self):
        self.check([("(410) 555-0123", "[PHONE]"), ("410.555.0123", "[PHONE]"), ("410-555-0123", "[PHONE]"),
                    ("+1 410 555 0123", "[PHONE]"), ("1-410-555-0123", "[PHONE]"), ("4105550123", "[PHONE]"),
                    ("call +44 20 7946 0958 today", "call [PHONE] today"),
                    ("+12 34", "+12 34")])                         # too few digits for a number

    def test_id(self):
        self.check([("SSN 123-45-6789", "SSN [ID]"), ("SSN 123 45 6789", "SSN [ID]"),
                    ("card 4111 1111 1111 1111", "card [ID]"), ("card 4111-1111-1111-1111", "card [ID]"),
                    ("card 4111111111111111", "card [ID]"), ("amex 378282246310005", "amex [ID]"),
                    ("ACCT123456789", "ACCT[ID]"), ("id 123456789012", "id [ID]"),
                    # Fails the Luhn check, and no group is 9 digits long: kept.
                    ("4111-1111-1111-1112", "4111-1111-1111-1112")])

    def test_address(self):
        self.check([("I live at 123 Main St.", "I live at [ADDRESS]"),
                    ("42B North Oak Avenue, Apt 4", "[ADDRESS]"),
                    ("1600 Pennsylvania Ave", "[ADDRESS]"), ("9 Elm Ct # 3", "[ADDRESS]"),
                    ("12 Old Mill Road Suite 200", "[ADDRESS]"),
                    ("Calle Luna 52", "[ADDRESS]"), ("Avenida Ponce de Leon 1500", "[ADDRESS]"),
                    ("Carr. Estatal 123", "[ADDRESS]"), ("Camino Los Gonzalez #7", "[ADDRESS]"),
                    ("P.O. Box 123", "[ADDRESS]"), ("PO Box 9", "[ADDRESS]"), ("po box 77", "[ADDRESS]")])

    def test_leave_alone(self):
        for text in ("2026", "12/31/2026", "2026-12-31", "top 5", "section 230", "18 U.S.C. 1030", "John 3:16",
                     "§ 2.2.5", "$1,250.00", "5 apples", "What is the statute of limitations?", ""):
            with self.subTest(text=text):
                self.assertEqual(scrub(text), text)
                self.assertEqual(find(text), [])

    def test_digit_guards(self):
        # A 16-digit card number is one ID, never a phone number plus leftovers.
        self.assertEqual(scrub("4111111111111111"), "[ID]")
        # A 20-digit run that fails Luhn is still a long number.
        self.assertEqual(scrub("41111111111111112222"), "[ID]")
        # Other scripts' digits are digits too.
        self.assertEqual(scrub("\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"), "[ID]")


class FindTests(unittest.TestCase):
    def test_sorted_and_never_overlapping(self):
        text = "jo@example.com, 410-555-0123, 123-45-6789, 12 Oak Street, PO Box 4"
        found = find(text)
        self.assertEqual([m.kind for m in found], ["email", "phone", "id", "address", "address"])
        self.assertEqual(found, sorted(found, key=lambda m: m.start))
        for first, second in zip(found, found[1:]):
            self.assertLessEqual(first.end, second.start)
        self.assertEqual(text[found[0].start:found[0].end], "jo@example.com")
        self.assertIsInstance(found[0], Match)

    def test_ties(self):
        # Ten digits are both a phone number and a long number: the same span, so KINDS order decides.
        self.assertEqual(find("4105550123"), [Match("phone", 0, 10)])
        # An earlier start wins over a longer later match.
        self.assertEqual([m.kind for m in find("12 Main St 410-555-0123")], ["address", "phone"])

    def test_luhn(self):
        self.assertTrue(pii_patterns._luhn("4111111111111111"))
        self.assertTrue(pii_patterns._luhn("378282246310005"))
        self.assertFalse(pii_patterns._luhn("4111111111111112"))

    def test_kinds_and_placeholders(self):
        self.assertEqual(pii_patterns.KINDS, ("email", "phone", "address", "id"))
        self.assertEqual(set(pii_patterns.PLACEHOLDER), set(pii_patterns.KINDS))


class SpeedTests(unittest.TestCase):
    def test_a_megabyte_in_under_two_seconds(self):
        texts = ["a" * 1_000_000, "word 1 " * 150_000, "1 " * 500_000, "1 a a a a " * 100_000, "9" * 1_000_000,
                 "1-" * 500_000, "+1 " * 330_000, "a." * 500_000, "calle " * 170_000, "x@" * 500_000]
        for text in texts:
            with self.subTest(start=text[:12]):
                started = time.monotonic()
                scrub(text)
                self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
