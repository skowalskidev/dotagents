#!/usr/bin/env python3
"""The real hc, apart from bin/herdr.test.py: its criterion is SKIPPED on a host without Herdr and runs on one with it."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import herdr  # noqa: E402


class LiveShape(unittest.TestCase):
    """The fake and the module agree with the real hc, read only."""
    def test_real_hc_error_and_list(self):
        r = herdr.get("no-such-terminal-herdr-test")
        if r.kind in ("missing", "timeout"):
            self.skipTest(r.message)
        self.assertEqual((r.code, r.kind), (3, "not_found"))
        self.assertIsInstance(herdr.terminals(), list)


if __name__ == "__main__":
    unittest.main()
