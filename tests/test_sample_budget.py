"""The retained projection has independent row, text and width bounds."""
import unittest
from unittest.mock import patch

from infra_artifact_ledger.sqlite_store import MetadataSample


class SampleBudgetTests(unittest.TestCase):
    def test_light_rows_above_previous_limit_and_exact_ceiling(self):
        sample = MetadataSample()
        row = ('artifact:1', 'artifact', '{}')
        for _ in range(6144):
            sample.add(row)
        self.assertIsNotNone(sample.rows, 'lost compact rows')
        self.assertEqual(len(sample.rows), 6144)
        sample.add(row)
        self.assertIsNone(sample.rows, 'accepted row 6145')

    def test_ascii_ceiling_and_no_prefix_reuse(self):
        sample = MetadataSample()
        sample.add(('x', 'record', 'a'*(3*1024*1024-7)))
        self.assertIsNotNone(sample.rows, 'lost compact text')
        sample.add(('', '', 'x'))
        self.assertIsNone(sample.rows, 'accepted excess text')
        sample.add(('x', 'kind', '{}'))
        self.assertIsNone(sample.rows, 'retained suffix')

    def test_wide_strings_and_mixed_rows(self):
        for ch in ('字', '😀', 'é'):
            with self.subTest(ch=ch):
                sample = MetadataSample()
                # A single non-ASCII code point charges its entire string
                # at the wide rate. Other fields keep their own rate.
                sample.add(('', '', 'a'*(1024*1024-2)+ch))
                sample.add(('a','b','cd'))
                self.assertIsNotNone(sample.rows, 'lost mixed rows')
                sample.add(('', '', 'e'))
                self.assertIsNone(sample.rows, 'accepted excess units')

    def test_all_original_text_still_fits(self):
        sample = MetadataSample()
        for _ in range(4096):
            sample.add(('', '', '😀'*256))
        self.assertIsNotNone(sample.rows)
        self.assertEqual(len(sample.rows), 4096)
        sample.add(('a','',''))
        self.assertIsNone(sample.rows)

    def test_limits_are_independent(self):
        row = ('x', '中', 'n')
        for n, chars, units, fits in ((2,6,12,True), (1,6,12,False),
                                      (2,5,12,False), (2,6,11,False)):
            with self.subTest(n=n, chars=chars, units=units), patch.multiple(
                    MetadataSample, MAX_ROWS=n, MAX_CHARACTERS=chars, MAX_TEXT_UNITS=units):
                sample = MetadataSample()
                sample.add(row)
                sample.add(row)
                self.assertEqual(sample.rows is not None, fits)


if __name__ == '__main__':
    unittest.main()
