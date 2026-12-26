import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from primus_gateway.core import Gateway, Registry
from primus_gateway.google_sheets import MAX_ROWS, SheetsTransport

try:
    from tests.test_google_sheets import FakeSession
except ImportError:  # ``unittest discover -s tests``
    from test_google_sheets import FakeSession


class SheetsUsageTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.lines = []
        registry = Registry()
        registry.add("demo.echo", lambda a: a, "echo", {}, enabled=True, read_only=True)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.gateway = Gateway(registry, Path(temp.name) / "rpc.db", "sheets:abc")
        self.addCleanup(self.gateway.close)

    def transport(self, **options):
        return SheetsTransport(self.session, "abc", report=self.lines.append, **options)

    def add(self, *ids):
        for rid in ids:
            self.session.requests.append(
                [rid, "tools.call",
                 json.dumps({"tool": "demo.echo", "arguments": {}}), "PENDING"])

    def warnings(self):
        return [line for line in self.lines if "WARNING" in line]

    def test_warns_when_a_tab_reaches_the_threshold(self):
        transport = self.transport(warn_rows=3)
        self.add("q0", "q1")
        while transport.poll(self.gateway):
            pass
        self.assertEqual(self.warnings(), [])
        self.add("q2", "q3")
        transport.poll(self.gateway)
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("request_rows=4 response_rows=2", self.warnings()[0])
        self.assertIn("oldest_pending=q2", self.warnings()[0])
        self.assertEqual(transport.last_stats["oldest_pending"], "q3")

    def test_warning_repeats_only_after_the_interval(self):
        transport = self.transport(warn_rows=1)
        self.add("q0")
        with patch("primus_gateway.google_sheets.time.monotonic", return_value=0):
            transport.poll(self.gateway)
            transport.poll(self.gateway)
        self.assertEqual(len(self.warnings()), 1)
        with patch("primus_gateway.google_sheets.time.monotonic", return_value=600):
            transport.poll(self.gateway)
        self.assertEqual(len(self.warnings()), 2)

    def test_size_matches_the_sheet_after_incremental_polls(self):
        transport = self.transport()
        self.add("q0", "q1")
        while transport.poll(self.gateway):
            pass
        transport.poll(self.gateway)
        self.assertEqual(transport.last_stats["read_mode"], "incremental")
        expected = sum(len(str(cell)) for rows in (self.session.requests, self.session.responses)
                       for row in rows[1:] for cell in row)
        self.assertEqual(transport.last_stats["chars"], expected)
        self.assertIsNone(transport.last_stats["oldest_pending"])

    def test_zero_disables_the_warning_and_bad_thresholds_are_rejected(self):
        self.add("q0")
        self.transport(warn_rows=0).poll(self.gateway)
        self.assertEqual(self.warnings(), [])
        for bad in (-1, MAX_ROWS + 1, 1.5):
            with self.assertRaises(ValueError):
                self.transport(warn_rows=bad)


if __name__ == "__main__":
    unittest.main()
