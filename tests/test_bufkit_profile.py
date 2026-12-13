"""Regression tests for header-driven BUFKIT profile decoding."""
import unittest

from bufkit_profile import CANONICAL_FIELDS, parse_bufkit_profile_block


class TestBufkitProfileParser(unittest.TestCase):
    def test_wrapped_eight_plus_two_values_are_reassembled(self):
        block = [
            "STIM = 261213/0000",
            "PRES TMPC TMWC DWPC THTE DRCT SKNT OMEG CFRL HGHT",
            "hPa C C C K deg kt Pa/s fraction m",
            "1000 5.0 4.0 3.0 280.0 180 10 0.0",
            "0.1 100",
            "900 -2.0 -3.0 -4.0 275.0 200 20 0.1",
            "0.2 1000",
        ]
        frame, reason = parse_bufkit_profile_block(block)
        self.assertEqual(reason, "ok")
        self.assertIsNotNone(frame)
        self.assertEqual(list(frame.columns), list(CANONICAL_FIELDS))
        self.assertEqual(frame["PRES"].tolist(), [1000.0, 900.0])
        self.assertEqual(frame["HGHT"].tolist(), [100.0, 1000.0])

    def test_header_order_is_respected_and_canonicalized(self):
        block = [
            "PRES HGHT TMPC TMWC DWPC THTE DRCT SKNT OMEG CFRL",
            "1000 100 5 4 3 280 180 10 0 0.1",
            "900 1000 -2 -3 -4 275 200 20 0.1 0.2",
        ]
        frame, reason = parse_bufkit_profile_block(block)
        self.assertEqual(reason, "ok")
        self.assertEqual(frame["PRES"].tolist(), [1000.0, 900.0])
        self.assertEqual(frame["HGHT"].tolist(), [100.0, 1000.0])
        self.assertEqual(frame["TMPC"].tolist(), [5.0, -2.0])

    def test_incomplete_header_fails_closed(self):
        frame, reason = parse_bufkit_profile_block([
            "PRES TMPC TMWC DWPC THTE DRCT SKNT OMEG",
            "1000 5 4 3 280 180 10 0",
        ])
        self.assertIsNone(frame)
        self.assertIn("incomplete BUFKIT header", reason)

    def test_ragged_numeric_record_fails_closed(self):
        frame, reason = parse_bufkit_profile_block([
            "PRES TMPC TMWC DWPC THTE DRCT SKNT OMEG CFRL HGHT",
            "1000 5 4 3 280 180 10 0 0.1 100",
            "900 4 3 2 279 180 10 0 0.1",
        ])
        self.assertIsNone(frame)
        self.assertIn("ragged numeric profile", reason)


if __name__ == "__main__":
    unittest.main()
