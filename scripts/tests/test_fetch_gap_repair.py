import os
import tempfile
import unittest
from unittest import mock

from scripts import fetch


class RunGapRepairTests(unittest.TestCase):
    def test_error_is_reported_and_swallowed(self):
        with tempfile.NamedTemporaryFile('r', delete=False) as out:
            path = out.name
        try:
            with mock.patch.object(fetch, 'repair_nav_gaps', side_effect=ValueError("bad\nrow")), \
                 mock.patch.dict(os.environ, {'GITHUB_OUTPUT': path}):
                self.assertEqual(fetch.run_gap_repair(30), [])
            with open(path) as f:
                self.assertEqual(f.read(), "gap_repair_error=ValueError: bad row\n")
        finally:
            os.unlink(path)

    def test_success_writes_no_output(self):
        with tempfile.NamedTemporaryFile('r', delete=False) as out:
            path = out.name
        try:
            with mock.patch.object(fetch, 'repair_nav_gaps', return_value=[{"x": 1}]), \
                 mock.patch.dict(os.environ, {'GITHUB_OUTPUT': path}):
                self.assertEqual(fetch.run_gap_repair(30), [{"x": 1}])
            with open(path) as f:
                self.assertEqual(f.read(), "")
        finally:
            os.unlink(path)
