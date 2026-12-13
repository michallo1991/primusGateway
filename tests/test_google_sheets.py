import json
import tempfile
import unittest
from pathlib import Path

from primus_gateway.core import Gateway, Registry
from primus_gateway.google_sheets import (
    SheetsTransport, REQUEST_HEADER, RESPONSE_HEADER, response_rows,
    responses_from, requests_from, spreadsheet_id, canonical, create_mailbox,
)


class Reply:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    def json(self):
        return self.value

    def raise_for_status(self):
        if self.error:
            raise self.error


class FakeSession:
    def __init__(self):
        self.requests = [REQUEST_HEADER[:]]
        self.responses = [RESPONSE_HEADER[:]]
        self.writes = []
        self.failure = None

    def get(self, url, **kwargs):
        self.read_params = kwargs["params"]
        return Reply({"valueRanges": [{"values": self.requests}, {"values": self.responses}]})

    def post(self, url, **kwargs):
        self.writes.append((url, kwargs))
        if url.endswith("/v4/spreadsheets"):
            return Reply({"spreadsheetId": "new-123"})
        self.responses.extend(kwargs["json"]["values"])
        failure, self.failure = self.failure, None
        return Reply(error=failure)


class SheetsTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.transport = SheetsTransport(self.session, "abc")
        self.registry = Registry()
        self.calls = []
        self.registry.add("demo.echo", lambda a: self.calls.append(a) or a,
                          "echo", {}, enabled=True, read_only=True)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.gateway = Gateway(self.registry, Path(self.temp.name) / "rpc.db", "sheets:abc")
        self.addCleanup(self.gateway.close)

    def test_round_trip_raw_and_repeated_poll(self):
        self.session.requests.append(["test1", "tools.call",
            '{"tool":"demo.echo","arguments":{"value":"=1+1"}}', "PENDING"])
        self.assertEqual(self.transport.poll(self.gateway), 1)
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.session.writes[0][1]["params"]["valueInputOption"], "RAW")
        self.assertIn(("valueRenderOption", "FORMULA"), self.session.read_params)
        self.assertEqual(responses_from(self.session.responses)["test1"][1],
                         {"result": {"value": "=1+1"}})

    def test_ambiguous_append_reconciles_without_execution(self):
        self.session.requests.append(["test2", "tools.call",
            '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        self.session.failure = TimeoutError("accepted before connection dropped")
        with self.assertRaises(TimeoutError):
            self.transport.poll(self.gateway)
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(len(self.calls), 1)

    def test_missing_response_replays_journal(self):
        self.session.requests.append(["test3", "tools.call",
            '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        self.transport.poll(self.gateway)
        self.session.responses = [RESPONSE_HEADER[:]]
        self.transport.poll(self.gateway)
        self.assertEqual(len(self.calls), 1)

    def test_chunking_and_duplicate_rows(self):
        raw = canonical({"op": "test", "args": {}})
        rows = response_rows("large", raw, {"result": {"text": "ż🙂" * 15000}})
        self.assertGreater(len(rows), 1)
        self.assertTrue(all(len(row[1]) <= 12000 for row in rows))
        self.assertEqual(responses_from([RESPONSE_HEADER, *rows, rows[0]])["large"][1],
                         {"result": {"text": "ż🙂" * 15000}})
        with self.assertRaisesRegex(ValueError, "incomplete response"):
            responses_from([RESPONSE_HEADER, *rows[:-1]])
        broken = rows[0][:]
        broken[1] += "x"
        with self.assertRaises(ValueError):
            responses_from([RESPONSE_HEADER, *rows, broken])

    def test_compact_unicode_and_legacy_rows_can_coexist(self):
        raw = canonical({"op": "test", "args": {}})
        result = {"result": {"text": "ż🙂" * 15000}}
        legacy = response_rows("legacy", raw, result)
        compact = response_rows("compact", raw, result, compact=True)
        self.assertLess(len(compact), len(legacy))
        self.assertTrue(all(len(row[1].encode("utf-16-le")) // 2 <= 48000
                            for row in compact))
        self.assertEqual(legacy[0][6], compact[0][6])
        decoded = responses_from([RESPONSE_HEADER, *legacy, *compact])
        self.assertEqual(decoded["legacy"][1], result)
        self.assertEqual(decoded["compact"][1], result)

    def test_poll_reports_timings(self):
        messages = []
        self.session.requests.append(["timer", "system.ping", "{}", "PENDING"])
        transport = SheetsTransport(self.session, "abc", compact=True, report=messages.append)
        self.assertEqual(transport.poll(self.gateway), 1)
        self.assertIn("parts=1", messages[0])
        self.assertIn("rpc=", messages[0])
        self.assertIn("write=", messages[0])
        self.assertEqual(transport.last_stats["pending"], 0)
        self.assertEqual(transport.last_stats["response_rows"], 1)
        self.assertEqual(transport.last_stats["requests"], 1)
        self.assertEqual(transport.poll(self.gateway), 0)
        self.assertEqual(len(messages), 1)

    def test_conflict_blocks_before_execution(self):
        self.session.requests.extend([
            ["same", "system.ping", "{}", "PENDING"],
            ["same", "tools.list", "{}", "PENDING"],
        ])
        with self.assertRaisesRegex(ValueError, "conflicting request ID"):
            self.transport.poll(self.gateway)
        self.assertEqual(self.session.writes, [])

    def test_completed_request_edit_blocks(self):
        self.session.requests.append(["a1", "system.ping", "{}", "PENDING"])
        self.transport.poll(self.gateway)
        self.session.requests[-1][1] = "tools.list"
        with self.assertRaisesRegex(ValueError, "completed request was modified"):
            self.transport.poll(self.gateway)

    def test_strict_headers_and_args(self):
        with self.assertRaises(ValueError):
            requests_from([["a", "system.ping", "{}", "PENDING"]])
        with self.assertRaises(ValueError):
            requests_from([REQUEST_HEADER, ["a", "system.ping", '{"x":1,"x":2}', "PENDING"]])
        self.assertEqual(spreadsheet_id("https://docs.google.com/spreadsheets/d/a_b/edit"), "a_b")
        self.assertEqual(create_mailbox(self.session, "Test"), "new-123")
        self.assertEqual(self.session.writes[-1][1]["json"]["sheets"][0]["properties"]["title"], "Requests")


if __name__ == "__main__":
    unittest.main()
