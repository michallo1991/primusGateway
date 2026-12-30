import json
import tempfile
import unittest
from unittest.mock import patch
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
        self.reads = []

    def get(self, url, **kwargs):
        self.read_params = kwargs["params"]
        ranges = [value for key, value in self.read_params if key == "ranges"]
        self.reads.append(ranges)
        columns = {"Requests!A1:D": (self.requests, 0, 4),
                   "Responses!A1:G": (self.responses, 0, 7),
                   "Responses!A1:A": (self.responses, 0, 1),
                   "Responses!B1": (self.responses[:1], 1, 2),
                   "Responses!C1:G": (self.responses, 2, 7)}
        values = []
        for name in ranges:
            rows, start, end = columns[name]
            projected = [row[start:end] for row in rows]
            for row in projected:
                while row and row[-1] == "":
                    row.pop()
            while projected and not projected[-1]:
                projected.pop()
            values.append({"values": projected})
        return Reply({"valueRanges": values})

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

    def test_serve_answers_queued_rows_in_one_cycle_from_one_read(self):
        for number in range(5):
            self.session.requests.append(
                ["q%d" % number, "tools.call",
                 json.dumps({"tool": "demo.echo", "arguments": {"n": number}}), "PENDING"])
        self.transport.serve(self.gateway, once=True)
        self.assertEqual([row[0] for row in self.session.responses[1:]],
                         ["q0", "q1", "q2", "q3", "q4"])
        self.assertEqual((len(self.session.reads), len(self.session.writes)), (1, 1))
        self.assertEqual(len(self.session.writes[0][1]["json"]["values"]), 5)
        self.assertEqual(self.transport.last_stats["pending"], 0)
        self.assertEqual(self.transport.last_stats["response_rows"], 5)
        self.assertEqual([call["n"] for call in self.calls], [0, 1, 2, 3, 4])

    def test_poll_limit_batches_answers_into_one_append_per_cycle(self):
        for number in range(3):
            self.session.requests.append(
                ["q%d" % number, "tools.call",
                 json.dumps({"tool": "demo.echo", "arguments": {"n": number}}), "PENDING"])
        self.assertEqual(self.transport.poll(self.gateway, limit=2), 2)
        self.assertEqual(len(self.session.writes), 1)
        self.assertEqual([row[0] for row in self.session.responses[1:]], ["q0", "q1"])
        self.assertEqual(self.transport.last_stats["pending"], 1)
        self.assertEqual(self.transport.last_stats["oldest_pending"], "q2")
        self.assertEqual(self.transport.poll(self.gateway, limit=2), 1)
        self.assertEqual(len(self.session.writes), 2)
        self.assertEqual([row[0] for row in self.session.responses[1:]],
                         ["q0", "q1", "q2"])

    def test_batched_append_is_split_before_the_transport_limit(self):
        for number in range(3):
            self.session.requests.append(
                ["q%d" % number, "tools.call",
                 json.dumps({"tool": "demo.echo", "arguments": {"n": number}}), "PENDING"])
        with patch("primus_gateway.google_sheets.MAX_APPEND_CHARS", 1):
            self.assertEqual(self.transport.poll(self.gateway, limit=8), 3)
        self.assertEqual(len(self.session.writes), 3)
        self.assertEqual([row[0] for row in self.session.responses[1:]], ["q0", "q1", "q2"])

    def test_failed_batched_append_replays_journal_without_rerunning(self):
        for number in range(2):
            self.session.requests.append(
                ["q%d" % number, "tools.call",
                 json.dumps({"tool": "demo.echo", "arguments": {"n": number}}), "PENDING"])
        post = self.session.post

        def fail(url, **kwargs):
            raise TimeoutError("never reached the server")

        self.session.post = fail
        with self.assertRaises(TimeoutError):
            self.transport.poll(self.gateway, limit=8)
        self.assertEqual([call["n"] for call in self.calls], [0, 1])
        self.assertEqual(len(self.session.responses), 1)
        self.session.post = post
        self.assertEqual(self.transport.poll(self.gateway, limit=8), 2)
        self.assertEqual([call["n"] for call in self.calls], [0, 1])
        self.assertEqual([row[0] for row in self.session.responses[1:]], ["q0", "q1"])
        self.assertEqual(len(self.session.writes), 1)

    def test_partially_written_batch_is_reconciled_from_journal(self):
        for number in range(2):
            self.session.requests.append(
                ["q%d" % number, "tools.call",
                 json.dumps({"tool": "demo.echo", "arguments": {"n": number}}), "PENDING"])
        post = self.session.post
        failed = []

        def partial(url, **kwargs):
            if not failed:
                failed.append(True)
                first = kwargs["json"]["values"][:1]
                self.session.responses.extend(first)
                raise TimeoutError("connection dropped after a partial batch")
            return post(url, **kwargs)

        self.session.post = partial
        with self.assertRaises(TimeoutError):
            self.transport.poll(self.gateway, limit=8)
        self.assertEqual([call["n"] for call in self.calls], [0, 1])
        self.assertEqual([row[0] for row in self.session.responses[1:]], ["q0"])
        self.session.post = post
        self.assertEqual(self.transport.poll(self.gateway, limit=8), 1)
        self.assertEqual([call["n"] for call in self.calls], [0, 1])
        self.assertEqual([row[0] for row in self.session.responses[1:]], ["q0", "q1"])
        self.assertEqual(len(self.session.writes), 1)
        self.assertEqual(len(self.session.writes[0][1]["json"]["values"]), 1)

    def test_slow_call_flushes_ready_answers_before_the_next_request(self):
        clock = [100.0]
        seen_writes = []
        self.registry.add("demo.slow",
                          lambda a: clock.__setitem__(0, clock[0] + 10) or {"slowed": True},
                          "slow", {}, enabled=True, read_only=True)
        self.registry.add("demo.probe",
                          lambda a: seen_writes.append(len(self.session.writes)) or {"ok": True},
                          "probe", {}, enabled=True, read_only=True)
        for rid, tool in (("q0", "demo.echo"), ("q1", "demo.slow"), ("q2", "demo.probe")):
            self.session.requests.append(
                [rid, "tools.call", json.dumps({"tool": tool, "arguments": {}}), "PENDING"])
        with patch("primus_gateway.google_sheets.time.monotonic",
                   side_effect=lambda: clock[0]):
            self.assertEqual(self.transport.poll(self.gateway, limit=8), 3)
        self.assertEqual(seen_writes, [1])  # q0/q1 were flushed before q2 ran
        self.assertEqual(len(self.session.writes), 2)
        self.assertEqual([row[0] for row in self.session.responses[1:]],
                         ["q0", "q1", "q2"])

    def test_large_request_accepted_by_the_mailbox_reaches_the_tool(self):
        text = "\u0105" * 7000  # 42,000 escaped characters
        self.session.requests.append(
            ["big", "tools.call", json.dumps({"tool": "demo.echo", "arguments": {"t": text}},
                                             ensure_ascii=False), "PENDING"])
        self.assertEqual(self.transport.poll(self.gateway), 1)
        self.assertEqual(self.calls, [{"t": text}])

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

    def test_strict_snapshot_still_rejects_conflicts_and_edits(self):
        self.session.requests.extend([
            ["same", "system.ping", "{}", "PENDING"],
            ["same", "tools.list", "{}", "PENDING"],
        ])
        with self.assertRaisesRegex(ValueError, "conflicting request ID"):
            self.transport.snapshot()
        with self.assertRaisesRegex(ValueError, "conflicting request ID"):
            requests_from(self.session.requests)

    def test_conflicting_id_is_quarantined_and_other_requests_still_run(self):
        messages = []
        transport = SheetsTransport(self.session, "abc", report=messages.append)
        self.session.requests.extend([
            ["same", "system.ping", "{}", "PENDING"],
            ["same", "tools.list", "{}", "PENDING"],
            ["good", "tools.call", '{"tool":"demo.echo","arguments":{"value":1}}', "PENDING"],
        ])
        self.assertEqual(transport.poll(self.gateway), 1)  # only the good one executed
        answers = responses_from(self.session.responses)
        self.assertEqual({"result": {"value": 1}}, answers["good"][1])
        self.assertEqual("request_id_conflict", answers["same"][1]["error"])
        self.assertEqual(1, len(self.calls))
        self.assertEqual(0, transport.poll(self.gateway))  # no repeat answer, no new execution
        self.assertEqual(1, sum(1 for row in self.session.responses[1:] if row[0] == "same"))
        self.assertEqual(1, sum("kwarantanna" in m and "same" in m for m in messages))

    def test_edit_of_completed_request_is_isolated_not_rerun(self):
        self.session.requests.append(["a1", "system.ping", "{}", "PENDING"])
        self.transport.poll(self.gateway)
        self.session.requests[-1][1] = "tools.list"
        self.session.requests.append(["b1", "tools.call", '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        before = len(self.session.responses)
        self.assertEqual(self.transport.poll(self.gateway), 1)
        self.assertEqual(before + 1, len(self.session.responses))  # only b1 added; a1 untouched
        with self.assertRaisesRegex(ValueError, "completed request was modified"):
            self.transport.snapshot()

    def test_unusable_ids_are_reported_once_and_valid_rows_still_run(self):
        messages = []
        transport = SheetsTransport(self.session, "abc", report=messages.append)
        for rid in ("", "contains spaces", 42):
            self.session.requests.append([rid, "system.ping", "{}", "PENDING"])
        self.session.requests.append(["good", "tools.call", '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        self.assertEqual(transport.poll(self.gateway), 1)
        self.assertEqual(set(responses_from(self.session.responses)), {"good"})
        self.assertEqual(transport.poll(self.gateway), 0)
        self.assertEqual(sum("(brak ID)" in message for message in messages), 1)

    def test_invalid_row_is_isolated_but_structural_damage_still_stops(self):
        self.session.requests.extend([
            ["bad1", "not an op!", "{}", "PENDING"],
            ["good", "tools.call", '{"tool":"demo.echo","arguments":{}}', "PENDING"],
        ])
        self.assertEqual(self.transport.poll(self.gateway), 1)
        self.assertEqual("request_id_conflict", responses_from(self.session.responses)["bad1"][1]["error"])
        self.session.requests.append(["half", "system.ping"])
        with self.assertRaisesRegex(ValueError, "incomplete mailbox row"):
            self.transport.poll(self.gateway)

    def test_idle_metadata_skips_result_cells(self):
        transport = SheetsTransport(self.session, "abc", idle_fast=True)
        self.session.requests.append(["first", "tools.call", canonical({"tool": "demo.echo",
            "arguments": {"value": "a" * 1000}}), "PENDING"])
        self.assertEqual(transport.poll(self.gateway), 1)
        self.assertEqual(transport.poll(self.gateway), 0)  # full audit after append
        full_bytes = transport.last_stats["read_bytes"]
        self.assertEqual(transport.poll(self.gateway), 0)
        self.assertEqual(transport.last_stats["read_calls"], 1)
        self.assertLess(transport.last_stats["read_bytes"], full_bytes)
        self.assertEqual(self.session.reads[-1], [
            "Requests!A1:D", "Responses!A1:A", "Responses!C1:G"])
        self.assertEqual(transport.last_stats["read_mode"], "metadata")
        self.assertEqual(transport.last_stats["response_rows"], 1)

    def test_new_request_forces_full_audit_before_dispatch(self):
        transport = SheetsTransport(self.session, "abc", idle_fast=True)
        self.session.requests.append(["first", "system.ping", "{}", "PENDING"])
        transport.poll(self.gateway)
        transport.poll(self.gateway)
        # Changing only Result is invisible in metadata, but must be
        # detected by the full audit triggered by a new request.
        self.session.responses[1][1] = "{}"
        self.assertEqual(transport.poll(self.gateway), 0)
        self.session.requests.append(["second", "tools.call",
            '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        with self.assertRaisesRegex(ValueError, "response integrity"):
            transport.poll(self.gateway)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.session.reads[-1], ["Requests!A1:D", "Responses!A1:G"])

    def test_periodic_full_audit_detects_result_only_edit(self):
        transport = SheetsTransport(self.session, "abc", idle_fast=True)
        self.session.requests.append(["first", "system.ping", "{}", "PENDING"])
        with patch("primus_gateway.google_sheets.time.monotonic", return_value=100):
            transport.poll(self.gateway)
            transport.poll(self.gateway)
        self.session.responses[1][1] = "{}"
        with patch("primus_gateway.google_sheets.time.monotonic", return_value=131):
            with self.assertRaisesRegex(ValueError, "response integrity"):
                transport.poll(self.gateway)

    def test_metadata_edit_and_ambiguous_append_force_full_read(self):
        transport = SheetsTransport(self.session, "abc", idle_fast=True)
        self.assertEqual(transport.poll(self.gateway), 0)
        self.session.requests.append(["second", "tools.call",
            '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        self.session.failure = TimeoutError("accepted before connection dropped")
        with self.assertRaises(TimeoutError):
            transport.poll(self.gateway)
        self.assertEqual(transport.poll(self.gateway), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.session.reads[-1], ["Requests!A1:D", "Responses!A1:G"])
        self.session.responses[1][5] = "0" * 64
        with self.assertRaisesRegex(ValueError, "response integrity"):
            transport.poll(self.gateway)

    def test_explicit_snapshot_never_uses_metadata_cache(self):
        transport = SheetsTransport(self.session, "abc", idle_fast=True)
        transport.poll(self.gateway)
        transport.poll(self.gateway)
        transport.snapshot()
        self.assertEqual(self.session.reads[-1], ["Requests!A1:D", "Responses!A1:G"])

    def test_incremental_idle_and_active_skip_historical_result_cells(self):
        self.assertEqual(self.transport.poll(self.gateway), 0)
        for rid in ("one", "two"):
            self.session.requests.append([rid, "system.ping", "{}", "PENDING"])
            self.assertEqual(self.transport.poll(self.gateway), 1)
            self.assertEqual(self.transport.last_stats["read_mode"], "incremental")
            self.assertEqual(self.transport.poll(self.gateway), 0)
            self.assertEqual(self.transport.last_stats["read_mode"], "incremental")
        self.assertEqual(self.session.reads[1:], [[
            "Requests!A1:D", "Responses!A1:A", "Responses!B1", "Responses!C1:G"]] * 4)
        self.assertEqual(set(responses_from(self.session.responses)), {"one", "two"})

    def test_incremental_metadata_divergence_falls_back_before_dispatch(self):
        self.session.requests.append(["one", "system.ping", "{}", "PENDING"])
        self.transport.poll(self.gateway)
        self.session.responses[1][5] = "0" * 64
        self.session.requests.append(["two", "tools.call",
            '{"tool":"demo.echo","arguments":{}}', "PENDING"])
        with self.assertRaisesRegex(ValueError, "response integrity"):
            self.transport.poll(self.gateway)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.session.reads[-2:], [
            ["Requests!A1:D", "Responses!A1:A", "Responses!B1", "Responses!C1:G"],
            ["Requests!A1:D", "Responses!A1:G"],
        ])

    def test_incremental_request_rewrite_and_unexpected_response_fall_back(self):
        self.session.requests.append(["one", "system.ping", "{}", "PENDING"])
        self.transport.poll(self.gateway)
        self.session.requests[1][1] = "tools.list"
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(self.transport.last_stats["read_mode"], "full")
        self.assertIn("one", self.transport.quarantined)
        self.session.requests[1][1] = "system.ping"
        self.transport.poll(self.gateway)
        self.session.responses.extend(response_rows("one", canonical({"op": "system.ping", "args": {}}),
                                                    responses_from(self.session.responses)["one"][1]))
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(self.transport.last_stats["read_mode"], "full")

    def test_incremental_does_not_match_boolean_part_to_integer(self):
        self.session.requests.append(["one", "system.ping", "{}", "PENDING"])
        self.transport.poll(self.gateway)
        self.session.responses[1][3] = True
        with self.assertRaisesRegex(ValueError, "invalid response row"):
            self.transport.poll(self.gateway)
        self.assertEqual(self.session.reads[-1], ["Requests!A1:D", "Responses!A1:G"])

    def test_incremental_periodic_audit_detects_result_only_edit(self):
        self.session.requests.append(["one", "system.ping", "{}", "PENDING"])
        with patch("primus_gateway.google_sheets.time.monotonic", return_value=100):
            self.transport.poll(self.gateway)
        self.session.responses[1][1] = "{}"
        with patch("primus_gateway.google_sheets.time.monotonic", return_value=131):
            with self.assertRaisesRegex(ValueError, "response integrity"):
                self.transport.poll(self.gateway)
        self.assertEqual(self.session.reads[-1], ["Requests!A1:D", "Responses!A1:G"])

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
