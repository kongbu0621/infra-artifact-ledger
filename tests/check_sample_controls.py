"""Fail at the intended budget boundary for each isolated single-fault variant."""
import inspect
import json
import textwrap
import unittest
from unittest.mock import patch

from infra_artifact_ledger.sqlite_store import MetadataSample
from test_sample_budget import SampleBudgetTests


def verify():
    source = textwrap.dedent(inspect.getsource(MetadataSample.add))
    controls = [
        ('wide', 'if value.isascii()', 'if True', 'wide_strings_and_mixed_rows',
         'accepted excess units', 3),
        ('narrow', 'if value.isascii()', 'if False', 'ascii_ceiling_and_no_prefix_reuse',
         'lost compact text', 1),
        ('rows', '>= self.MAX_ROWS', '> self.MAX_ROWS', 'light_rows_above_previous_limit_and_exact_ceiling',
         'accepted row 6145', 1),
        ('characters', 'self.remaining < 0', 'self.remaining < -1', 'ascii_ceiling_and_no_prefix_reuse',
         'accepted excess text', 1),
        ('exact', 'self.text_units < 0', 'self.text_units <= 0', 'all_original_text_still_fits',
         'unexpectedly None', 1),
    ]
    results = {}
    for name, before, after, suffix, diagnosis, count in controls:
        assert source.count(before) == 1
        ns = {}
        exec(source.replace(before, after), ns)
        method = 'test_' + suffix
        report = unittest.TestResult()
        with patch.object(MetadataSample, 'add', ns['add']):
            SampleBudgetTests(method).run(report)
        assert report.testsRun == 1 and not report.errors and not report.skipped
        assert len(report.failures) == count
        for case, trace in report.failures:
            assert method in case.id() and 'AssertionError' in trace and diagnosis in trace
        results[name] = count
    return results


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Requires assertions')
    print(json.dumps(verify(), sort_keys=True))
